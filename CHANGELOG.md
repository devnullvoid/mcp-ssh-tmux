# Changelog

## 0.2.10

- Harden SSH connection setup and restrict MCP operations to SSH panes created by the server.
- Keep managed SSH sessions available across MCP restarts. When upgrading from 0.2.9 or earlier, open a new SSH connection in MCP to manage that host. Existing windows can still be accessed manually with `tmux -L mcp-ssh attach -t mcp-ssh`.
