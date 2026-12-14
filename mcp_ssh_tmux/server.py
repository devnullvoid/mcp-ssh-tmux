import os
import re
import asyncio
from typing import Optional
from fastmcp import FastMCP
from fastmcp.server.lifespan import lifespan
from .session_manager import TmuxSessionManager

async def session_reaper():
    """Background task to periodically clean up dead sessions."""
    while True:
        try:
            # Clean up sessions dead for more than 24 hours
            get_manager().cleanup_dead_windows(max_age_seconds=24 * 3600)
        except Exception:
            pass
        await asyncio.sleep(3600) # Run every hour

@lifespan
async def app_lifespan(server):
    # Startup: Start the background reaper
    reaper_task = asyncio.create_task(session_reaper())
    yield
    # Shutdown: Stop the reaper
    reaper_task.cancel()
    try:
        await reaper_task
    except asyncio.CancelledError:
        pass

mcp = FastMCP("ssh-tmux", lifespan=app_lifespan)
_session_manager: Optional[TmuxSessionManager] = None

def get_manager() -> TmuxSessionManager:
    """Lazy-initialize the session manager."""
    global _session_manager
    if _session_manager is None:
        _session_manager = TmuxSessionManager()
    return _session_manager

def get_snapshot_with_hints(session_id: str, lines: int = 40) -> str:
    """Capture snapshot and append helpful hints about the session state."""
    manager = get_manager()
    snapshot = manager.get_snapshot(session_id, lines=lines)

    # Check for dead pane first — overrides other hints
    window = manager.get_window(session_id)
    if window and manager._is_pane_dead(window.active_pane):
        return snapshot + "\n\n[INFO: The SSH connection is closed. This is the final terminal output. Use close_session() to clean up.]"

    last_line = snapshot.splitlines()[-1] if snapshot.strip() else ""
    hint = ""
    if re.search(r"[$#>%]\s*$", last_line):
        hint = "\n\n[INFO: A shell prompt was detected at the end of the screen. The command has likely finished.]"
    elif re.search(r"\[[Yy]/[Nn]\]|password:|passphrase:", last_line, re.IGNORECASE):
        hint = "\n\n[INFO: The session appears to be waiting for interactive input (e.g., a password or confirmation).]"

    return snapshot + hint

@mcp.tool()
def open_session(host: str, username: Optional[str] = None, port: Optional[int] = None) -> str:
    """Open a new SSH session in a tmux window. Returns the session_id.
    
    The host can be an SSH config alias or a hostname/IP. The session_id will be in the format 'user@host-<id>'.
    The initial snapshot is included in the response to verify connection success."""
    try:
        window_id = get_manager().open_ssh(host, username, port)
    except ValueError as exc:
        return f"Error: {exc}"
    return f"Session opened. ID: {window_id}\n\nInitial Snapshot:\n{get_snapshot_with_hints(window_id)}"

@mcp.tool()
async def send_command(session_id: str, command: str, lines: int = 40, timeout: float = 2.0) -> str:
    """Send a command to an active session and return the screen snapshot.
    
    This tool automatically polls waiting for the command to complete.
    The response includes [INFO: ...] hints about detected prompts or interactive input requests.
    
    For long-running commands (builds, downloads, etc.), use get_snapshot() to check progress periodically.
    Do NOT close the session while processes are running - they will be terminated.
    
    Args:
        session_id: The ID of the session (format: user@host-<id>).
        command: The command to send.
        lines: Number of lines to capture from the end of the screen and tmux scrollback (default 40).
        timeout: Max seconds to poll for command completion (default 2.0). Increase for slower commands like package installs.
    """
    try:
        get_manager().send_keys(session_id, command)
        
        # Poll until a prompt appears, output settles, or timeout
        loop = asyncio.get_event_loop()
        start_time = loop.time()
        snapshot = ""
        while loop.time() - start_time < timeout:
            await asyncio.sleep(0.2)
            snapshot = get_snapshot_with_hints(session_id, lines=lines)
            # If we see a prompt info hint, the command likely finished
            if "[INFO: A shell prompt was detected" in snapshot:
                break
            # If we see an interactive prompt hint, return immediately
            if "[INFO: The session appears to be waiting for interactive input" in snapshot:
                break
                
        return snapshot
    except ValueError as e:
        return str(e)

@mcp.tool()
def send_keys(session_id: str, keys: str) -> str:
    """Send raw keystrokes to a session without appending Enter.
    
    Use this for:
    - Interrupting commands: keys="C-c" (Ctrl+C)
    - Sending EOF: keys="C-d" (Ctrl+D)
    - Interactive input: keys="yes" (without submitting)
    - Special keys: keys="Enter", keys="Tab", keys="BSpace"
    
    Tmux key notation: C-x (Ctrl), M-x (Alt), S-x (Shift). Multiple keys: "C-c Enter"
    After sending keys, use get_snapshot() to see the result.
    
    Args:
        session_id: The ID of the session (format: user@host-<id>).
        keys: Keys to send using tmux notation.
    """
    try:
        get_manager().send_keys(session_id, keys, literal=True)
        return f"Keys sent: {keys}\n\nUse get_snapshot() to see the result."
    except ValueError as e:
        return str(e)

@mcp.tool()
def get_snapshot(session_id: str, lines: int = 40) -> str:
    """Get the current screen state of a session.
    
    Use this to check on long-running commands without sending new input.
    The response includes [INFO: ...] hints about detected prompts or interactive states.
    
    Args:
        session_id: The ID of the session (format: user@host-<id>).
        lines: Number of lines to capture from the end of the screen and tmux scrollback (default 40).
    """
    return get_snapshot_with_hints(session_id, lines=lines)

@mcp.tool()
def list_sessions() -> str:
    """List all SSH sessions, including dead ones (SSH connection closed but pane not yet cleaned up).

    Dead sessions still have their terminal output available via get_snapshot().
    Use close_session() to clean them up."""
    sessions = get_manager().list_windows()
    if not sessions:
        return "No active sessions."
    lines = []
    for s in sessions:
        label = f"- {s['window_id']}"
        if s.get("dead"):
            label += " [DEAD — SSH connection closed, use get_snapshot() then close_session()]"
        lines.append(label)
    return "\n".join(lines)

@mcp.tool()
def close_session(session_id: str) -> str:
    """Close an active SSH session and return its final screen state.
    
    WARNING: Closing a session will terminate any running processes in that session.
    For long-running tasks (builds, downloads, etc.), leave the session open until
    the task completes. You can monitor progress using get_snapshot() without closing.
    """
    snapshot = get_snapshot_with_hints(session_id)
    get_manager().close_window(session_id)
    return f"Session {session_id} closed.\n\nFinal Snapshot:\n{snapshot}"

@mcp.tool()
def cleanup_dead_sessions(max_age_seconds: Optional[int] = None) -> str:
    """Kill all sessions where the SSH connection has closed.
    
    Args:
        max_age_seconds: Optional. Only kill sessions that have been dead for at least this many seconds.
                        If omitted, all dead sessions are killed immediately.
    """
    killed = get_manager().cleanup_dead_windows(max_age_seconds=max_age_seconds)
    if not killed:
        return "No dead sessions to cleanup."
    return f"Cleaned up {len(killed)} dead session(s): {', '.join(killed)}"

@mcp.resource("ssh-tmux://{session_id}/snapshot")
def get_session_snapshot_resource(session_id: str) -> str:
    """Live snapshot of the terminal screen."""
    return get_snapshot_with_hints(session_id)

@mcp.tool()
async def read_remote_file(
    session_id: str,
    remote_path: str,
    fallback_lines: int = 200,
) -> str:
    """Read a file from the remote host using the established session.
    
    Prefer this over running 'cat' via send_command/get_snapshot when you want file contents.
    send_command() and get_snapshot() only return the last N lines of visible terminal output.

    read_remote_file() attempts a direct SSH file read first so agents can get the full file
    instead of just the pane tail. If that is not possible, it falls back to reading via the
    existing PTY. `fallback_lines` controls how much tmux history to inspect during that PTY
    fallback (default 200). Best for text files such as configs, logs, and source code."""
    try:
        content = await get_manager().read_file(
            session_id,
            remote_path,
            fallback_lines=fallback_lines,
        )
        return content if content else f"No content found for {remote_path} or file read timed out."
    except Exception as e:
        return f"Error reading remote file: {str(e)}"

@mcp.tool()
def write_remote_file(session_id: str, remote_path: str, content: str, append: bool = False) -> str:
    """Write content to a file on the remote host using the established session.
    
    Use this tool to write file contents instead of using echo, redirection, or heredocs with send_command.
    This method handles large files, binary data, and special characters correctly."""
    try:
        get_manager().write_file(session_id, remote_path, content, append)
        return f"Successfully wrote to {remote_path}"
    except Exception as e:
        return f"Error writing remote file: {str(e)}"

def run():
    """Entry point for the server."""
    transport = os.getenv("FASTMCP_TRANSPORT", "stdio")
    port_str = os.getenv("FASTMCP_PORT", "8000")
    try:
        port = int(port_str)
    except ValueError:
        port = 8000
    
    # Map 'http' to the modern 'streamable-http' standard
    if transport == "http":
        transport = "streamable-http"

    if transport in ["sse", "streamable-http"]:
        # HTTP-based transports require a port
        mcp.run(transport=transport, port=port)
    else:
        mcp.run(transport=transport)

if __name__ == "__main__":
    run()
