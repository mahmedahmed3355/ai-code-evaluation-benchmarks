#!/bin/sh
# Bring the MCP server up, then hand over to whatever command the runtime supplies.
#
# Runtimes disagree about who launches the tool server. One runs the image's entrypoint
# and expects the server to be listening by the time the solver starts; one ignores
# entrypoint and command entirely and runs the task's own startup command; harbor keeps
# the entrypoint but replaces the command with `sleep infinity` and probes
# [environment.healthcheck] afterwards. `task-mcp-healthcheck --start` is idempotent by
# probe — it starts a server only when the MCP handshake fails — so all three converge on
# it without ever stacking a second copy.
#
# A server that fails to come up is not this script's failure to report: every runtime
# gates on a real tools/list handshake and classifies the miss as infrastructure. Blocking
# the handover here would turn that into a hang instead.
set -e

task-mcp-healthcheck --start >/dev/null 2>&1 || true

if [ "$#" -eq 0 ]; then
    exit 0
fi
exec "$@"
