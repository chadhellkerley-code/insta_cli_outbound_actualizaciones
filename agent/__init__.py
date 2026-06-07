"""Local agent package for Insta CLI Outbound.

This package contains a lightweight launcher and agent that run on the
client's machine.  The launcher ensures that all dependencies and
directories exist, checks for updates and starts the main agent.  The
agent exposes a simple HTTP API on a local port (default 43125) so
that the web UI can send commands (start campaign, stop campaign,
load accounts, etc.).

To generate a Windows executable from this package you can use
PyInstaller.  See the README for instructions.
"""
