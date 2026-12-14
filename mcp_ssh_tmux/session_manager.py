import json
import libtmux
import uuid
import subprocess
import re
import shlex
import time
from typing import Optional, List, Dict, Any
from .validation import CommandValidator

class TmuxSessionManager:
    READ_FILE_FALLBACK_HISTORY_LINES = 200
    CONNECTION_OPTION = "@mcp-ssh-connection"

    def __init__(self, session_name: str = "mcp-ssh", socket_name: str = "mcp-ssh"):
        self.session_name = session_name
        self.socket_name = socket_name
        self.server = libtmux.Server(socket_name=socket_name)
        self._dead_since: Dict[str, float] = {}
        self.command_validator = CommandValidator()

    @property
    def session(self):
        """Find the existing tmux session without creating a local shell."""
        return self.server.sessions.get(session_name=self.session_name, default=None)

    @staticmethod
    def _ssh_destination(host: str, username: Optional[str], port: Optional[int]) -> List[str]:
        # SSH config can interpolate destination values into local shell commands.
        if host.startswith("-") or not re.fullmatch(
            r"[A-Za-z0-9_.-]+|[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]+(?:%[A-Za-z0-9_.-]+)?", host
        ):
            raise ValueError("Invalid SSH host")
        if username and (username.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_.@+-]+", username)):
            raise ValueError("Invalid SSH username")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("Invalid SSH port")

        args = []
        if username:
            args.extend(["-l", username])
        if port is not None:
            args.extend(["-p", str(port)])
        return [*args, "--", host]

    def _resolve_connection(
        self, host: str, username: Optional[str] = None, port: Optional[int] = None
    ) -> Dict[str, str]:
        """Resolve display names using the same destination as the SSH launch."""
        destination = self._ssh_destination(host, username, port)
        try:
            result = subprocess.run(
                ["ssh", "-G", *destination], capture_output=True, text=True, check=True
            )
        except subprocess.CalledProcessError:
            return {"hostname": host}
        return dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)

    def open_ssh(self, host: str, username: Optional[str] = None, port: Optional[int] = None) -> str:
        """Open a new SSH connection in a new tmux window."""
        destination = self._ssh_destination(host, username, port)
        config = self._resolve_connection(host, username, port)
        resolved_host = config.get("hostname", host)
        resolved_user = username or config.get("user")
        display_name = f"{resolved_user}@{resolved_host}" if resolved_user else resolved_host
        display_name = re.sub(r"[^A-Za-z0-9_.@%:+-]", "_", display_name)
        window_name = f"{display_name}-{uuid.uuid4().hex[:4]}"

        # Start with an empty pane so even an immediate SSH failure can be captured.
        session = self.session
        if session is None:
            result = self.server.cmd(
                "new-session", "-d", "-s", self.session_name, "-x", "120", "-y", "40",
                "-n", window_name, "-P", "-F", "#{window_id}", "",
            )
        else:
            result = session.cmd(
                "new-window", "-d", "-n", window_name, "-P", "-F", "#{window_id}", "",
                target=f"{session.session_id}:",
            )
        if result.returncode:
            raise RuntimeError("Could not create SSH window: " + " ".join(result.stderr))
        window = libtmux.Window.from_window_id(server=self.server, window_id=result.stdout[0])
        try:
            pane = window.active_pane
            window.set_option("remain-on-exit", "on")
            result = pane.cmd(
                "respawn-pane", "-k", "--", "ssh", "-e", "none", *destination
            )
            if result.returncode:
                raise RuntimeError("Could not start SSH: " + " ".join(result.stderr))
            window.set_option(self.CONNECTION_OPTION, json.dumps({
                "pane": pane.pane_id, "host": host, "user": username, "port": port,
            }))
        except Exception:
            window.kill()
            raise
        return window_name

    def _window_connection(self, window) -> Optional[dict]:
        result = window.cmd("show-options", "-wqv", self.CONNECTION_OPTION)
        if result.returncode or not result.stdout:
            return None
        connection = json.loads(result.stdout[0])
        pane = window.active_pane
        if pane is None or connection["pane"] != pane.pane_id:
            return None
        return connection

    def get_window(self, window_id: str):
        session = self.session
        window = session.windows.get(window_name=window_id, default=None) if session else None
        return window if window and self._window_connection(window) else None

    def _is_pane_dead(self, pane) -> bool:
        """Return True if the pane's process has exited."""
        try:
            result = pane.cmd("display-message", "-p", "#{pane_dead}")
            return result.stdout == ["1"]
        except Exception:
            return False

    def list_windows(self) -> List[Dict[str, Any]]:
        """List all SSH windows, including dead ones."""
        windows = []
        now = time.time()
        session = self.session
        if session is None:
            return windows
        for w in session.windows:
            if not self._window_connection(w):
                continue
            window_id = w.window_name
            pane = w.active_pane
            dead = self._is_pane_dead(pane)
            
            if dead:
                if window_id not in self._dead_since:
                    self._dead_since[window_id] = now
            else:
                self._dead_since.pop(window_id, None)
                
            windows.append({
                "window_id": window_id, 
                "dead": dead,
                "dead_since": self._dead_since.get(window_id)
            })
        return windows

    def cleanup_dead_windows(self, max_age_seconds: Optional[int] = None) -> List[str]:
        """Kill all dead windows, optionally older than max_age_seconds.
        Returns a list of killed window IDs."""
        killed = []
        now = time.time()
        # We need to list windows first to check timestamps
        # list_windows() updates self._dead_since
        for w in self.list_windows():
            if w["dead"]:
                should_kill = True
                if max_age_seconds is not None:
                    dead_since = w.get("dead_since")
                    if dead_since and (now - dead_since) < max_age_seconds:
                        should_kill = False
                
                if should_kill:
                    self.close_window(w["window_id"])
                    killed.append(w["window_id"])
        return killed

    def _strip_ansi(self, text: str) -> str:
        """Strip all ANSI escape sequences."""
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
        text = re.sub(r"\x1b\][^\x07]*\x07", "", text)
        text = re.sub(r"\x1b\][^\x1b]*\x1b\\", "", text)
        text = re.sub(r"\x1b[PX^_][^\x1b]*\x1b\\", "", text)
        text = re.sub(r"<\d+>", "", text)
        text = re.sub(r"[\r\x00\u240c\u23ce]", "", text)
        text = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
        return text

    def get_snapshot(self, window_id: str, lines: int = 40) -> str:
        """Capture the current screen of the tmux window and clean it."""
        window = self.get_window(window_id)
        if not window:
            return f"Error: Window {window_id} not found."
        
        pane = window.active_pane
        # Capture the specified number of lines. 
        # Using '-' for history (e.g. '-100' for last 100 lines including scrollback)
        raw_lines = pane.capture_pane(start=f"-{lines}" if lines > 40 else None)
        
        if len(raw_lines) > lines:
            raw_lines = raw_lines[-lines:]
            
        raw_text = "\n".join(raw_lines)
        return self._strip_ansi(raw_text)

    def _build_ssh_command(self, window_id: str) -> List[str]:
        """Build a direct SSH command for out-of-band file transfer attempts."""
        window = self.get_window(window_id)
        connection = self._window_connection(window) if window else None
        if connection is None:
            raise ValueError(f"Window {window_id} not found")
        destination = self._ssh_destination(connection["host"], connection["user"], connection["port"])
        return [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            "-o", "RemoteCommand=none", *destination,
        ]

    def _read_file_via_direct_ssh(self, window_id: str, remote_path: str) -> Optional[str]:
        """Try to read the remote file via a fresh SSH exec instead of pane capture."""
        cmd = self._build_ssh_command(window_id)
        cmd.append(f"cat -- {shlex.quote(remote_path)}")

        result = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            return None
        return result.stdout.decode("utf-8", errors="replace")

    def _write_file_via_direct_ssh(self, window_id: str, remote_path: str, content: str, append: bool = False) -> bool:
        """Try to write a file via a fresh SSH exec using tee. Returns True on success."""
        cmd = self._build_ssh_command(window_id)
        tee_flag = "-a " if append else ""
        tee_cmd = f"tee {tee_flag}-- {shlex.quote(remote_path)} > /dev/null"
        cmd.append(tee_cmd)

        result = subprocess.run(
            cmd,
            input=content.encode("utf-8"),
            capture_output=True,
            check=False,
        )
        return result.returncode == 0

    def send_keys(self, window_id: str, keys: str, literal: bool = False):
        """Send keys to the tmux window after validation.
        
        Args:
            window_id: The window identifier
            keys: Keys to send (can include tmux key notation like C-c, C-d)
            literal: If True, send keys without Enter and skip command validation
        """
        if not literal:
            is_valid, error = self.command_validator.validate_command(keys, check_dangerous=True, pty_aware=True)
            if not is_valid:
                raise ValueError(f"Command validation failed: {error}")

        window = self.get_window(window_id)
        if not window:
            raise ValueError(f"Window {window_id} not found")

        pane = window.active_pane
        if self._is_pane_dead(pane):
            raise ValueError(
                f"Session {window_id} is no longer active (SSH connection closed). "
                "Use get_snapshot() to read any remaining output, then close_session() to clean up."
            )

        if literal:
            # Split into separate args so tmux interprets key names
            # e.g. "yes Enter" → tmux send-keys yes Enter
            self._send_pane_keys(pane, *keys.split())
        else:
            self._send_pane_keys(pane, keys, "Enter")

    @staticmethod
    def _send_pane_keys(pane, *keys: str):
        # tmux parses trailing semicolons as command separators, even in argv.
        escaped = [key[:-1] + r"\;" if key.endswith(";") else key for key in keys]
        pane.cmd("send-keys", "--", *escaped)

    async def read_file(
        self,
        window_id: str,
        remote_path: str,
        fallback_lines: Optional[int] = None,
    ) -> str:
        """Read a remote text file, preferring a direct SSH exec over pane capture."""
        window = self.get_window(window_id)
        if not window:
            raise ValueError(f"Window {window_id} not found")

        direct_content = self._read_file_via_direct_ssh(window_id, remote_path)
        if direct_content is not None:
            return direct_content

        pane = window.active_pane
        marker = f"__MCP_EOF_{uuid.uuid4().hex[:8]}__"
        quoted_path = shlex.quote(remote_path)
        cmd = f" cat -- {quoted_path} && echo {marker}"
        history_lines = fallback_lines or self.READ_FILE_FALLBACK_HISTORY_LINES
        
        self._send_pane_keys(pane, cmd, "Enter")
        
        import asyncio
        max_attempts = 10
        for attempt in range(max_attempts):
            await asyncio.sleep(0.5)
            # Keep PTY fallback bounded so long-lived sessions do not dump massive scrollback.
            snapshot = "\n".join(
                pane.capture_pane(start=f"-{history_lines}")
            )
            
            if marker in snapshot:
                # Find the command line and marker line
                lines = snapshot.splitlines()
                cmd_idx = None
                marker_idx = None
                
                for i, line in enumerate(lines):
                    if cmd.strip() in line or f"cat {remote_path}" in line:
                        cmd_idx = i
                    if marker in line:
                        marker_idx = i
                
                # Extract content between command and marker
                if cmd_idx is not None and marker_idx is not None and marker_idx > cmd_idx:
                    content_lines = lines[cmd_idx + 1:marker_idx]
                    return self._strip_ansi("\n".join(content_lines)).strip()
        
        return ""

    def write_file(self, window_id: str, remote_path: str, content: str, append: bool = False):
        """Write content to a remote file, preferring a direct SSH exec over PTY."""
        window = self.get_window(window_id)
        if not window:
            raise ValueError(f"Window {window_id} not found")

        if self._write_file_via_direct_ssh(window_id, remote_path, content, append):
            return

        # PTY fallback: base64-encode to avoid shell quoting issues
        import base64
        pane = window.active_pane
        encoded_content = base64.b64encode(content.encode()).decode()
        redirect = "-a " if append else ""
        cmd = f" echo '{encoded_content}' | base64 -d | tee {redirect}-- {shlex.quote(remote_path)} > /dev/null"
        self._send_pane_keys(pane, cmd, "Enter")

    def close_window(self, window_id: str):
        """Close a managed window. tmux removes a session when its last window closes."""
        window = self.get_window(window_id)
        if window:
            window.kill()
            self._dead_since.pop(window_id, None)
