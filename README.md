<a name="readme-top"></a>

<div align="center">
  <h1 align="center">PulseCode SDK</h1>
</div>


<div align="center">
  <a href="https://github.com/pulsecode-ai/pulsecode-sdk/blob/develop/LICENSE"><img src="https://img.shields.io/github/license/pulsecode-ai/pulsecode-sdk?style=for-the-badge&color=blue" alt="MIT License"></a>
  <hr>
</div>

The PulseCode SDK provides Python, TypeScript, and REST APIs for **building agents that work with code**.

You can use the PulseCode SDK for:
* One-off tasks, like building a README for your repo
* Routine maintenance tasks, like updating dependencies
* Major tasks that involve multiple agents, like refactors and rewrites

Importantly, agents can either use the local machine as their workspace, or run inside ephemeral workspaces
(e.g. in Docker or Kubernetes) using the Agent Server.


## Quick Start

Here's what building with the SDK looks like:

```python
import os

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool


llm = LLM(
    model="gpt-5.5",
    api_key=os.getenv("LLM_API_KEY"),
)

agent = Agent(
    llm=llm,
    tools=[
        Tool(name=TerminalTool.name),
        Tool(name=FileEditorTool.name),
        Tool(name=TaskTrackerTool.name),
    ],
)

cwd = os.getcwd()
conversation = Conversation(agent=agent, workspace=cwd)

conversation.send_message("Write 3 facts about the current project into FACTS.txt.")
conversation.run()
print("All done!")
```


For local development from this repository, run `make build` to install the workspace dependencies and pre-commit hooks.

## Repository boundaries

This repository owns the canonical Python SDK and Agent Server implementation as well as the browser-compatible [TypeScript client](clients/typescript/). It owns agents, tools, conversations, workspaces, events, the REST/WebSocket API, and typed client access to that API.

The normal flow is SDK/Agent Server → OpenAPI contract → `clients/typescript`. Backend behavior and endpoints belong in the Python SDK or Agent Server packages; browser-compatible client access belongs in `clients/typescript`.

## Examples

The `examples/` directory contains comprehensive usage examples:

- **Standalone SDK** (`examples/01_standalone_sdk/`) - Basic agent usage, custom tools, and core workflows
- **Remote Agent Server** (`examples/02_remote_agent_server/`) - Client-server architecture and WebSocket connections
- **GitHub Workflows** (`examples/03_github_workflows/`) - CI/CD integration and automated workflows
- **Skills and Plugins** (`examples/05_skills_and_plugins/`) - AgentSkills, plugins, and marketplace examples

## Skills for modern package tooling

If you enable public skills with `AgentContext(load_public_skills=True)`, the default
`extensions` marketplace includes, for example, `uv` and `deno` skills.
Agents can automatically pick up current package-management guidance for repositories
that use markers like `uv.lock`, `deno.json`, `deno.jsonc`, or `deno.lock`.

See `examples/01_standalone_sdk/03_activate_skill.py` for a minimal example that
turns on public skill loading.

## Contributing

For development setup, testing, and contribution guidelines, see [DEVELOPMENT.md](DEVELOPMENT.md).

## Community

- [GitHub Repository](https://github.com/pulsecode-ai/pulsecode-sdk) - Source code and issues


