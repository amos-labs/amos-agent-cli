# Set up AMOS on a Mac

The Mac runs the agent terminal and renders PDFs locally. The Windows AMOS server runs Qwen on the RTX 5090 and hosts the family network drive. GitHub distributes the harness, its built-in agents and its bundled skills. Existing conversations and account credentials stay on the device where they were created.

## First launch

1. Connect the Mac to the same Tailscale network as AMOS. If this is the Mac you used to test Qwen, open Tailscale and check that it is connected. [Tailscale for macOS](https://tailscale.com/docs/install/mac)
2. In Terminal, install the command-line dependencies using Homebrew. If Homebrew is new to this Mac, follow its installation and shell setup instructions first. [Homebrew](https://brew.sh/)

   ```sh
   brew install gh uv ripgrep poppler
   ```

3. Open Google Chrome once if you plan to make quote PDFs. If Chrome or Chromium is already in Applications, you can use that installation. To install Chrome through Homebrew, run `brew install --cask google-chrome`. [Google Chrome cask](https://formulae.brew.sh/cask/google-chrome)
4. Clone the repository and launch the agent.

   ```sh
   mkdir -p ~/Work/code-projects
   cd ~/Work/code-projects
   gh repo clone amos-labs/amos-agent-cli
   cd amos-agent-cli
   ./agent
   ```

   To configure personal self-hosted endpoints (such as your Tailscale RTX 5090 server or private MCP tenant URLs) without modifying the tracked `providers.json`, place overrides in `~/.config/amos-agent-cli/providers.local.json`.

   The launcher uses uv to provision Python 3.12 and the dependencies on first use. It preserves your current working directory. To work in a different checkout, pass `--repo /path/to/project` or enter `/cd /path/to/project` at the agent prompt.

5. At the prompt, enter `/skills pdf`, then send `hello`. The first command checks the local installation. A reply from `amos-local/qwen3.8-27b` confirms the connection to the server. On the previously configured Mac the harness can reuse `~/.config/amos-local-ai/api-key`. For a new Mac, a missing key, or an HTTP 401, type `/key amos-local` and paste the current AMOS API key at the masked prompt. It is saved in your macOS login keychain. An exported `AMOS_LOCAL_AI_API_KEY` takes precedence over saved credentials.

For future terminal launches, run `~/Work/code-projects/amos-agent-cli/agent` from your work folder. To update the code and dependencies, quit the agent, run `git -C ~/Work/code-projects/amos-agent-cli pull --ff-only`, and launch again. The Omarchy window controls require a Linux host.

For coding jobs in the Mac app, complete the [worker setup](../README.md#coding-jobs-from-the-cli-and-mac), including its local virtual environment and `amos-coding-agent` launcher. Keep Homebrew's `ripgrep` package installed: Finder does not inherit your terminal's shell setup. Coding launches append the standard Homebrew locations and the worker's `.venv/bin` after the existing `PATH`. If `rg` is still missing, submission stops with an installation message. Approved checks on macOS use the native sandbox with read-only source files and no network access.

## Use the network drive

1. With Tailscale connected, open Finder and press **⌘K** for **Go → Connect to Server**. Enter `smb://amos.your-tailnet.ts.net/LabShare`. The **+** button saves the address for next time. [Apple’s guide to connecting to a server](https://support.apple.com/guide/mac-help/connect-mac-shared-computers-servers-mchlp1140/mac)
2. Click **Connect**, choose **Registered User**, and sign in as `AMOS\<your-username>` with that account’s **Windows password**. Finder can remember it in Keychain. The AMOS API key is for model calls. Use the same Tailscale address at home and while traveling.
3. In Finder, open **amos_labs → quotes**. It contains the editable HTML, the original PDF and the redesigned preview. Open PDFs with Preview, or drag finished documents into this folder from your Mac. Eject the share in Finder when finished.

The share maps to `C:\LabShare` on Windows. On Omarchy, enter the same SMB address in the file manager’s location bar. Once Finder connects, a Mac normally mounts it at `/Volumes/LabShare`. To open the quotes folder directly, run:

```sh
open /Volumes/LabShare/amos_labs/quotes
```

To have AMOS work with these files, enter `/cd /Volumes/LabShare/amos_labs/quotes` in the agent and ask for a new quote with a distinct filename. On reconnect, use the volume name shown by Finder if macOS added a suffix. If Finder cannot reach AMOS, confirm that the Windows server is awake and both devices are connected to Tailscale. If Finder reaches the sign-in screen but rejects the login, check the Windows credentials.
