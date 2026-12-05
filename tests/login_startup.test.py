#!/usr/bin/env python3
"""Run the real omaplace QML service against a synthetic Hyprland session.

Usage: python3 tests/login_startup.test.py [--source /path/to/omaplace]
Requires Quickshell with Hyprland support. The real desktop is never contacted.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time

FAKE_HYPRCTL = r'''#!/usr/bin/env python3
import json, os, re, sys, time
from pathlib import Path
rt = Path(os.environ["XDG_RUNTIME_DIR"]) / "omaplace"
if sys.argv[1] == "workspacerules":
    print("[]")
    raise SystemExit
if sys.argv[1] != "eval":
    raise SystemExit(1)
expr = sys.argv[2]
reply = re.search(r'io.open\("([^"]+)", "w"\)', expr)
if not reply:
    raise SystemExit
ans = "ok"
if '.open_file(' in expr:
    plan = Path(re.search(r'\.open_file\("([^"]+)"', expr)[1]).read_text()
    run = re.search(r'run\s*=\s*"([^"]+)"', plan)[1]
    kind = "restore" if 'kind = "session"' in plan else "desktop"
    old_status = json.loads((rt / "status.json").read_text()) if (rt / "status.json").exists() else {}
    busy = (rt / "hold").exists() or (kind == "desktop" and old_status.get("state") == "running")
    with (rt / "calls").open("a") as f:
        print(kind, "busy" if busy else "started", file=f)
    pause = rt / "pause-dispatch"
    if pause.exists() and pause.read_text().startswith(kind + ":"):
        cut = pause.read_text().split(":")[1]
        pause.unlink()
        if cut == "before":
            (rt / "cut").touch()
            time.sleep(10)
            raise SystemExit
    else:
        cut = ""
    if busy:
        ans = "busy:" + ("r9-99" if cut == "other-owner" else old_status["run"])
    else:
        state = {"run": run, "state": "running" if (kind == "restore" and cut != "terminal") or cut == "after" else "done", "items": [{"state": "moved"}]}
        assert "login = true" in plan
        if state["state"] != "running":
            (rt / ("login-status-" + run + ".json")).write_text(json.dumps(state))
        shared = {"run": "r9-99", "state": "done", "items": []} if cut == "overwrite" else state
        (rt / "status-next").write_text(json.dumps(shared))
        (rt / "status-next").replace(rt / "status.json")
    if cut in ("after", "terminal"):
        (rt / "cut").touch()
        time.sleep(10)
Path(reply[1]).write_text("omaplace:" + ans)
if '.open_file(' in expr and cut in ("busy-reply", "other-owner") and ans.startswith("busy:"):
    (rt / "cut").touch()
    time.sleep(10)
'''

def wait_for(predicate, seconds, label):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.025)
    raise AssertionError(f"Timed out waiting for {label}")

def respond(server):
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            request = conn.recv(4096)
            conn.sendall(b"[]" if b"monitors" in request or b"workspaces" in request else b"{}")

def exercise(source, simulate_reload=False, restore_terminal=None, second_refusal=False, restart_cut=None, restore_cut=None, restart_refused=False, overwrite=False):
    with tempfile.TemporaryDirectory(prefix="oml-") as directory:
        base = Path(directory)
        start = int(time.time())
        signature = f"f00ba4_{start}_1"
        previous = f"f00ba4_{start - 600}_1"
        runtime = base / "run"
        rt = runtime / "omaplace"
        sockdir = runtime / "hypr" / signature
        sockdir.mkdir(parents=True)
        rt.mkdir()
        runtime.chmod(0o700)
        home = base / "home"
        cfg = home / ".config/omaplace"
        state = home / ".local/state/omaplace"
        cfg.mkdir(parents=True)
        state.mkdir(parents=True)
        timeout = "request_timeout_s = 2\n" if restore_terminal or "before" in (restore_cut, restart_cut) else ""
        (cfg / "config.toml").write_text('restore_at_login = "auto"\n' + timeout)
        layout = "scrolling" if restore_terminal else "full"
        (cfg / "scenes.toml").write_text(
            f'[scene.example]\nplan = true\nlayout = "{layout}"\nopen_at_login = true\nhome_slot = 1\n'
            '[scene.example.window.1]\nclass = "org.example.Editor"\nzone = 1\nrect = "0 0 1 1"\n'
        )
        (state / "sessions.json").write_text(json.dumps([{"instance": previous, "saved_at": start - 60}]))
        (state / f"session-{previous}.json").write_text(json.dumps({
            "monitors": [{"fp": {"identity": "test"}}],
            "windows": [{"class": "org.example.Editor", "slot": 1, "monitor": 0, "order": 1, "rect": [0, 0, 1, 1]}],
        }))
        shim = base / "bin"
        shim.mkdir()
        (shim / "hyprctl").write_text(FAKE_HYPRCTL)
        (shim / "hyprctl").chmod(0o755)
        (shim / "omarchy-notification-send").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$XDG_RUNTIME_DIR/notices"\n')
        (shim / "omarchy-notification-send").chmod(0o755)
        (base / "Service.qml").symlink_to(source / "Service.qml")
        (base / "js").symlink_to(source / "js")
        (base / "shell.qml").write_text("import Quickshell\nShellRoot { Service {} }\n")
        env = {
            "PATH": f"{shim}:/usr/bin:/bin", "HOME": str(home), "XDG_RUNTIME_DIR": str(runtime),
            "QT_QPA_PLATFORM": "offscreen", "HYPRLAND_INSTANCE_SIGNATURE": signature, "LC_ALL": "C.UTF-8",
        }
        opens = rt / "calls"
        status = rt / "status.json"
        if restart_refused:
            if restart_refused in ("reply", "other"):
                (rt / "pause-dispatch").write_text("desktop:" + ("busy-reply" if restart_refused == "reply" else "other-owner"))
            (cfg / "config.toml").write_text('restore_at_login = "auto"\nrequest_timeout_s = 12\n')
        if restore_cut:
            (rt / "pause-dispatch").write_text("restore:" + restore_cut)
        def calls():
            return opens.read_text().splitlines() if opens.exists() else []
        def set_status(value):
            (rt / "status-test").write_text(json.dumps(value))
            (rt / "status-test").replace(status)

        with socket.socket(socket.AF_UNIX) as ipc, socket.socket(socket.AF_UNIX) as events:
            ipc.bind(str(sockdir / ".socket.sock"))
            ipc.listen()
            threading.Thread(target=respond, args=(ipc,), daemon=True).start()
            events.bind(str(sockdir / ".socket2.sock"))
            events.listen()
            events.settimeout(0.1)
            with (base / "quickshell.log").open("w+") as log:
                proc = subprocess.Popen([shutil.which("quickshell"), "--no-color", "-p", str(base / "shell.qml")],
                                        env=env, stdout=log, stderr=subprocess.STDOUT)
                peer = None
                try:
                    wait_for(lambda: (rt / "workspace-plan.lua").exists(), 2, "initial workspace rules")
                    time.sleep(2)
                    before_reload = calls()
                    if simulate_reload:
                        if status.exists():
                            (rt / "hold").touch()
                            set_status({**json.loads(status.read_text()), "state": "interrupted"})
                        try:
                            peer, _ = events.accept()
                            peer.sendall(b"configreloaded>>\n")
                        except TimeoutError:
                            assert before_reload, "service did not subscribe to config reloads"
                    (rt / "login.json").write_text(json.dumps({"instance": signature, "plans": ["example"]}))
                    if simulate_reload:
                        time.sleep(1.4)
                        assert calls()[:2] != ["restore started", "desktop busy"], (
                            "reproduced: restore interrupted by reload, then login plan rejected as busy"
                        )
                        assert calls() == [], f"startup ignored the quiet period after reload: {calls()}"
                    if restore_cut:
                        wait_for((rt / "cut").exists, 4, "restore interruption")
                        restore_marker = rt / ("restore-done-" + signature)
                        assert not restore_marker.exists()
                        assert status.exists() == (restore_cut != "before")
                        attempt_path = rt / ("login-attempt-" + signature + "-.json")
                        original = json.loads(attempt_path.read_text())
                        proc.kill()
                        proc.wait(timeout=3)
                        proc = subprocess.Popen([shutil.which("quickshell"), "--no-color", "-p", str(base / "shell.qml")],
                                                env=env, stdout=log, stderr=subprocess.STDOUT)
                        if restore_cut == "after":
                            time.sleep(3.4)
                            assert calls() == ["restore started"], calls()
                            current = json.loads(status.read_text())
                            set_status({**current, "state": "partial"})
                        wait_for((rt / ("login-done-" + signature)).exists, 9, "desktop after interrupted restore")
                        assert calls() == ["restore started", "desktop started"], calls()
                        retained = json.loads(attempt_path.read_text())
                        assert retained["id"] == original["id"] and retained["run"] == original["run"]
                        assert retained["phase"] == "terminal"
                        if restore_cut != "before":
                            assert retained["result"]["state"] == ("partial" if restore_cut == "after" else "done")
                        (rt / "login.json").write_text(json.dumps({"instance": signature, "plans": ["example"]}))
                        time.sleep(0.3)
                        assert calls() == ["restore started", "desktop started"], calls()
                        print(f"restore restart: {restore_cut}, original request retained without replay")
                        return
                    wait_for(lambda: status.exists(), 4, "session restore to start")
                    assert calls() == ["restore started"], calls()
                    assert not (runtime / "notices").exists(), "a run was reported complete early"
                    expected = ["restore started", "desktop started"]
                    terminal = {**json.loads(status.read_text()), "state": restore_terminal or "done"}
                    if restore_terminal:
                        wait_for(lambda: calls() == ["restore started", "desktop busy"], 16 if restart_refused else 3, "refused early plan")
                        if second_refusal:
                            (rt / "hold").touch()
                        expected = ["restore started", "desktop busy",
                                    "desktop busy" if second_refusal else "desktop started"]
                    if restart_refused:
                        attempt = rt / ("login-attempt-" + signature + "-example.json")
                        if restart_refused in ("reply", "other"):
                            wait_for((rt / "cut").exists, 3, "compositor busy reply")
                        else:
                            wait_for(lambda: attempt.exists() and json.loads(attempt.read_text())["phase"] == "refused",
                                     3, "durable busy refusal")
                        refused = json.loads(attempt.read_text())
                        assert refused["phase"] == ("pending" if restart_refused in ("reply", "other") else "refused")
                        proc.kill()
                        proc.wait(timeout=3)
                        proc = subprocess.Popen([shutil.which("quickshell"), "--no-color", "-p", str(base / "shell.qml")],
                                                env=env, stdout=log, stderr=subprocess.STDOUT)
                    if restart_refused == "other":
                        expected = ["restore started", "desktop busy"]
                        (rt / ("login-status-" + terminal["run"] + ".json")).write_text(json.dumps(terminal))
                        terminal = {"run": "r9-99", "state": "done", "items": []}
                    if overwrite:
                        (rt / "pause-dispatch").write_text("desktop:overwrite")
                    if restart_cut:
                        (rt / "pause-dispatch").write_text("desktop:" + restart_cut)
                    set_status(terminal)
                    if restart_cut:
                        wait_for(lambda: (rt / "cut").exists(), 3, "dispatch interruption")
                        marker = rt / ("login-done-" + signature)
                        assert not marker.exists(), "the queue already drained"
                        dispatched = json.loads(status.read_text())
                        assert (dispatched["run"] != terminal["run"]) == (restart_cut != "before")
                        attempt_path = rt / ("login-attempt-" + signature + "-example.json")
                        original = json.loads(attempt_path.read_text())
                        if restart_cut == "terminal":
                            dispatched = {"run": "manual", "state": "done", "items": []}
                            set_status(dispatched)
                        proc.kill()
                        proc.wait(timeout=3)
                        proc = subprocess.Popen([shutil.which("quickshell"), "--no-color", "-p", str(base / "shell.qml")],
                                                env=env, stdout=log, stderr=subprocess.STDOUT)
                        if restart_cut == "after":
                            time.sleep(3.4)
                            assert not marker.exists()
                            assert calls() == expected
                            dispatched["state"] = "done"
                            set_status(dispatched)
                        wait_for(marker.exists, 8, "restarted service to finish the login queue")
                        assert calls() == expected, calls()
                        assert json.loads(status.read_text()) == dispatched
                        recovered = json.loads((rt / ("result-" + original["id"] + ".json")).read_text())
                        if restart_cut == "before":
                            assert recovered["reason"] == "ambiguous login attempt"
                        else:
                            assert recovered["run"] == original["run"] and recovered["state"] == "done"
                    wait_for(lambda: calls() == expected, 6 if restart_refused else 3, "queued desktop plan")
                    wait_for(lambda: (rt / ("login-done-" + signature)).exists(), 8 if restart_refused else 3, "completed desktop plan")
                    assert (rt / ("restore-done-" + signature)).exists()
                    if overwrite:
                        result = json.loads(next(rt.glob("result-q2-*.json")).read_text())
                        assert result["ok"] and result["run"] != "r9-99"
                    if restore_terminal:
                        restore = next(rt.glob("result-q1-*.json"))
                        assert json.loads(restore.read_text())["reason"] == "timeout"
                        plan = next(rt.glob("result-q2-*.json"))
                        result = json.loads(plan.read_text())
                        if restart_refused == "other":
                            assert result["code"] == "busy" and "first_refusal" not in result
                            assert calls() == expected
                            return
                        if restart_refused:
                            retried = json.loads(attempt.read_text())
                            assert retried["id"] == refused["id"]
                            assert retried["originalRun"] == refused["run"] and retried["retry"]
                            assert retried["run"] != refused["run"]
                        assert result["first_refusal"] == "busy"
                        assert result["restore_run"] == terminal["run"]
                        assert result["restore_result"]["state"] == restore_terminal
                        assert result["retried_after_restore"] is True
                        assert result["first_refusal_note"] == "mode not switched: the plan's desktop is not there"
                        assert result["ok"] == (not second_refusal)
                        assert result["note"] == "mode not switched: the plan's desktop is not there"
                    # A repeated login request for this instance cannot replay accepted launches.
                    (rt / "login.json").write_text(json.dumps({"instance": signature, "plans": ["example"]}))
                    time.sleep(0.3)
                    assert calls() == expected, calls()
                    print(f"login handoff: {restore_terminal or 'normal'}, expected calls: {expected}")
                except BaseException:
                    log.seek(0)
                    print(log.read(), end="")
                    print(calls(), (runtime / "notices").read_text() if (runtime / "notices").exists() else "")
                    raise
                finally:
                    if peer:
                        peer.close()
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=3)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    for cut in ("before", "after", "terminal"):
        exercise(args.source.resolve(), restore_cut=cut)
    for cut in ("before", "after", "terminal"):
        exercise(args.source.resolve(), restart_cut=cut)
    exercise(args.source.resolve(), simulate_reload=True)
    exercise(args.source.resolve())
    exercise(args.source.resolve(), restore_terminal="partial")
    exercise(args.source.resolve(), restore_terminal="interrupted", second_refusal=True)
    exercise(args.source.resolve(), restore_terminal="partial", restart_refused=True)
    exercise(args.source.resolve(), restore_terminal="partial", restart_refused="reply")
    exercise(args.source.resolve(), restore_terminal="partial", restart_refused="other")
    exercise(args.source.resolve(), overwrite=True)
