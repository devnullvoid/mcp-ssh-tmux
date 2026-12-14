import json

import pytest
import time
from unittest.mock import MagicMock, patch, AsyncMock
from mcp_ssh_tmux.session_manager import TmuxSessionManager

@pytest.fixture
def mock_tmux():
    with patch('libtmux.Server') as mock_server:
        mock_instance = mock_server.return_value
        mock_session = MagicMock()
        # Mock server.sessions.get
        mock_instance.sessions.get.return_value = mock_session
        yield mock_instance, mock_session

def managed_window(name="win-id", host="remote-host", user=None, port=None):
    window = MagicMock(window_name=name)
    window.active_pane.pane_id = "%1"
    window.cmd.return_value.returncode = 0
    window.cmd.return_value.stdout = [json.dumps({
        "pane": "%1", "host": host, "user": user, "port": port,
    })]
    return window


def test_list_without_session_does_not_create_one(mock_tmux):
    server, _ = mock_tmux
    server.sessions.get.return_value = None
    manager = TmuxSessionManager()

    assert manager.list_windows() == []
    assert "not found" in manager.get_snapshot("bash")
    server.new_session.assert_not_called()
    server.cmd.assert_not_called()


@pytest.mark.parametrize(("host", "user", "port"), [
    ("-invalid", None, None),
    ("example.com extra", None, None),
    ("example.com", "-invalid", None),
    ("example.com", "two words", None),
    ("example.com", None, 65536),
])
def test_reject_invalid_destination_before_ssh_or_tmux(mock_tmux, host, user, port):
    server, _ = mock_tmux
    manager = TmuxSessionManager()
    with patch("subprocess.run") as run, pytest.raises(ValueError):
        manager.open_ssh(host, user, port)

    run.assert_not_called()
    server.sessions.get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_refuse_unmanaged_pane(mock_tmux, registered):
    _, session = mock_tmux
    window = managed_window(name="user@host-abcd")
    if registered:
        window.active_pane.pane_id = "%2"
    else:
        window.cmd.return_value.stdout = []
    session.windows.get.return_value = window
    session.windows.__iter__.return_value = iter([window])
    manager = TmuxSessionManager()

    assert manager.list_windows() == []
    assert "not found" in manager.get_snapshot(window.window_name)
    with patch("subprocess.run") as run:
        with pytest.raises(ValueError, match="not found"):
            manager.send_keys(window.window_name, "Enter", literal=True)
        with pytest.raises(ValueError, match="not found"):
            await manager.read_file(window.window_name, "/tmp/test.txt")
        with pytest.raises(ValueError, match="not found"):
            manager.write_file(window.window_name, "/tmp/test.txt", "data")
        run.assert_not_called()
    manager.close_window(window.window_name)
    window.kill.assert_not_called()
    window.active_pane.cmd.assert_not_called()


def test_raw_keys_keep_tmux_options_and_separators_literal(mock_tmux):
    _, session = mock_tmux
    window = managed_window()
    session.windows.get.return_value = window
    manager = TmuxSessionManager()

    manager.send_keys("win-id", "-n text; Enter", literal=True)

    window.active_pane.cmd.assert_called_with("send-keys", "--", "-n", r"text\;", "Enter")


def test_session_manager_init(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager(session_name="test-session")
    
    assert manager.session_name == "test-session"
    assert manager.socket_name == "mcp-ssh"
    # Access the session property to trigger the call
    _ = manager.session
    mock_instance.sessions.get.assert_called_with(session_name="test-session", default=None)

def test_session_manager_custom_socket():
    with patch('libtmux.Server') as mock_server:
        manager = TmuxSessionManager(session_name="test-session", socket_name="custom-socket")
        assert manager.socket_name == "custom-socket"
        mock_server.assert_called_with(socket_name="custom-socket")

def test_resolve_connection_success(mock_tmux):
    with patch('subprocess.run') as mock_run:
        mock_run.return_value.stdout = "hostname devnull-vm\nuser jon\nport 2222\n"
        manager = TmuxSessionManager()
        config = manager._resolve_connection("devnull-vm")
        
        assert config["hostname"] == "devnull-vm"
        assert config["user"] == "jon"
        assert config["port"] == "2222"

def test_strip_ansi(mock_tmux):
    manager = TmuxSessionManager()
    text_with_ansi = "\x1b[31mError\x1b[0m: \x1b[1mBold\x1b[0m"
    clean_text = manager._strip_ansi(text_with_ansi)
    assert clean_text == "Error: Bold"

def test_open_ssh_naming(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()
    
    with patch.object(manager, '_resolve_connection') as mock_resolve:
        mock_resolve.return_value = {"hostname": "remote-host", "user": "admin"}
        
        mock_window = managed_window()
        mock_session.cmd.return_value.returncode = 0
        mock_session.cmd.return_value.stdout = ["@123"]
        mock_window.active_pane.cmd.return_value.returncode = 0

        with patch("libtmux.Window.from_window_id", return_value=mock_window):
            window_id = manager.open_ssh("my-alias", port=2222)

        assert window_id.startswith("admin@remote-host-")
        mock_window.active_pane.cmd.assert_called_once_with(
            "respawn-pane", "-k", "--", "ssh", "-e", "none", "-p", "2222", "--", "my-alias"
        )

def test_list_multiple_windows(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()
    
    # Mock multiple windows
    win1 = managed_window()
    win1.window_name = "user@host1-aaaa"
    win2 = managed_window()
    win2.window_name = "user@host1-bbbb" # Same host, different ID
    win3 = managed_window()
    win3.window_name = "admin@host2-cccc" # Different host
    
    mock_session.windows = [win1, win2, win3]
    
    sessions = manager.list_windows()
    assert len(sessions) == 3
    ids = [s["window_id"] for s in sessions]
    assert "user@host1-aaaa" in ids
    assert "user@host1-bbbb" in ids
    assert "admin@host2-cccc" in ids

def test_cleanup_dead_windows(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()
    
    # Mock one live and one dead window
    live_win = managed_window()
    live_win.window_name = "live-win"
    dead_win = managed_window()
    dead_win.window_name = "dead-win"
    
    # Mock session.windows to be a list that also has a .get method
    windows = [live_win, dead_win]
    mock_windows = MagicMock()
    mock_windows.__iter__.side_effect = lambda: iter(windows)
    
    def mock_get(window_name=None, default=None):
        for w in windows:
            if w.window_name == window_name:
                return w
        return default
        
    mock_windows.get.side_effect = mock_get
    mock_session.windows = mock_windows
    
    # Mock _is_pane_dead
    with patch.object(manager, '_is_pane_dead') as mock_is_dead:
        def side_effect(pane):
            return pane == dead_win.active_pane
        mock_is_dead.side_effect = side_effect
        
        # Initial list to establish "dead_since"
        manager.list_windows()
        assert "dead-win" in manager._dead_since
        assert "live-win" not in manager._dead_since
        
        # Cleanup with a future max_age (should not kill)
        future_time = time.time() + 100
        with patch('time.time', return_value=future_time):
            killed = manager.cleanup_dead_windows(max_age_seconds=300)
            assert len(killed) == 0
            
        # Cleanup with a past max_age (should kill)
        past_time = time.time() + 1000
        with patch('time.time', return_value=past_time):
            killed = manager.cleanup_dead_windows(max_age_seconds=300)
            assert len(killed) == 1
            assert killed[0] == "dead-win"
            dead_win.kill.assert_called_once()

@pytest.mark.asyncio
async def test_read_file_logic(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()
    
    mock_window = managed_window()
    mock_pane = mock_window.active_pane
    mock_session.windows.get.return_value = mock_window
    
    # In read_file, we use pane.capture_pane() directly
    # and we call get_snapshot which also calls capture_pane
    
    with patch.object(manager, "_read_file_via_direct_ssh", return_value=None):
        with patch('uuid.uuid4') as mock_uuid:
            mock_uuid.return_value.hex = "MARKER_LONG_HEX"
            expected_marker = "__MCP_EOF_MARKER_L__"
            
            # Setup mock for pane.capture_pane used in read_file
            mock_pane.capture_pane.return_value = [
                f"user@host:~$ cat /tmp/test.txt && echo {expected_marker}",
                "file content",
                f"{expected_marker}"
            ]
            
            
            with patch('asyncio.sleep', new_callable=AsyncMock):
                content = await manager.read_file("win-id", "/tmp/test.txt")
                assert content == "file content"

@pytest.mark.asyncio
async def test_read_file_prefers_direct_ssh(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()
    mock_window = managed_window(user="admin", port=2222)
    mock_session.windows.get.return_value = mock_window

    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = b"full file contents\n"

        content = await manager.read_file("win-id", "/tmp/test.txt")

        assert content == "full file contents\n"
        mock_window.active_pane.send_keys.assert_not_called()
        mock_run.assert_called_once()
        ssh_cmd = mock_run.call_args.args[0]
        assert ssh_cmd[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
        assert "-p" in ssh_cmd
        assert ssh_cmd[-7:-1] == ["-l", "admin", "-p", "2222", "--", "remote-host"]
        assert ssh_cmd[-1] == "cat -- /tmp/test.txt"

@pytest.mark.asyncio
async def test_read_file_falls_back_to_pane_capture(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()

    mock_window = managed_window()
    mock_pane = mock_window.active_pane
    mock_session.windows.get.return_value = mock_window

    with patch.object(manager, "_read_file_via_direct_ssh", return_value=None):
        with patch("uuid.uuid4") as mock_uuid:
            mock_uuid.return_value.hex = "MARKER_LONG_HEX"
            expected_marker = "__MCP_EOF_MARKER_L__"
            mock_pane.capture_pane.return_value = [
                f"user@host:~$ cat -- /tmp/test.txt && echo {expected_marker}",
                "file content",
                expected_marker,
            ]

            with patch("asyncio.sleep", new_callable=AsyncMock):
                content = await manager.read_file("win-id", "/tmp/test.txt")

            assert content == "file content"
            mock_pane.capture_pane.assert_called_with(
                start=f"-{manager.READ_FILE_FALLBACK_HISTORY_LINES}"
            )

@pytest.mark.asyncio
async def test_read_file_uses_custom_fallback_lines(mock_tmux):
    mock_instance, mock_session = mock_tmux
    manager = TmuxSessionManager()

    mock_window = managed_window()
    mock_pane = mock_window.active_pane
    mock_session.windows.get.return_value = mock_window

    with patch.object(manager, "_read_file_via_direct_ssh", return_value=None):
        with patch("uuid.uuid4") as mock_uuid:
            mock_uuid.return_value.hex = "MARKER_LONG_HEX"
            expected_marker = "__MCP_EOF_MARKER_L__"
            mock_pane.capture_pane.return_value = [
                f"user@host:~$ cat -- /tmp/test.txt && echo {expected_marker}",
                "file content",
                expected_marker,
            ]

            with patch("asyncio.sleep", new_callable=AsyncMock):
                content = await manager.read_file(
                    "win-id",
                    "/tmp/test.txt",
                    fallback_lines=500,
                )

            assert content == "file content"
            mock_pane.capture_pane.assert_called_with(start="-500")
