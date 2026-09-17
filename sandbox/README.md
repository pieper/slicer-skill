# Disposable Slicer coding sandbox on vast.ai

Rent a GPU desktop for a few cents an hour, get 3D Slicer, VS Code, the Zoo Code agent and
slicer-skill wired together automatically, and throw the machine away when you are done.
An AI agent that can run arbitrary Python inside Slicer belongs on a machine you do not
care about, which is the point of this setup (see the security notes in the
[main README](../README.md)).

| File | Runs on | Does |
|---|---|---|
| [launch.sh](launch.sh) | your machine | finds a US-hosted RTX 3070-or-better offer, rents it, waits, reports the URLs, tears it down |
| [remote-setup.sh](remote-setup.sh) | the instance, unattended at boot | installs Slicer, VS Code, Zoo Code, uv, slicer-skill; writes the agent and Slicer configuration |

What is automated: everything up to a desktop with Slicer's MCP server starting by itself.
What is not: entering your OpenRouter key and base URL (Zoo Code only takes these through
its settings panel), and the privacy switches in your OpenRouter account.

## 1. One-time preparation (your machine)

```bash
uv tool install vastai          # or: pip install vastai
vastai set api-key <key>        # from https://cloud.vast.ai/manage-keys/
```

Add an SSH public key at <https://cloud.vast.ai/manage-keys/> if you want `./launch.sh ssh`
to work. If that key is not one of ssh's defaults, set `SANDBOX_SSH_KEY=~/.ssh/<key>`; if it
has a passphrase, load it first with `ssh-add`. SSH is a convenience only: nothing in the
setup depends on it. Keep a small prepaid balance on the account; it is the hard cap on what a
forgotten instance can cost.

## 2. Launch

```bash
./launch.sh offers     # free: shows what would be rented
./launch.sh up         # asks for confirmation, then rents the cheapest match
```

`up` waits for the container, prints the addresses, then follows the remote setup until it
prints `SANDBOX-READY`. Expect 2 to 10 minutes for the image pull on a host that has not
cached it, plus 4 to 8 minutes of setup. If the progress lines do not appear in your
terminal, the setup is still running on the box; check it with either of these:

```bash
./launch.sh ssh tail -f /var/log/slicer-sandbox.log
./launch.sh status     # re-prints the URLs at any time
```

## 3. Open the desktop

1. Go to <https://cloud.vast.ai/instances/> and press **Open** on the instance. This opens
   the Instance Portal and signs you in. The direct URL printed by `launch.sh` works too.
   By default the portal and desktop are served over plain HTTP, as in vast's own
   template (the WebRTC video itself is always encrypted). Launch with
   `SANDBOX_HTTPS=1 ./launch.sh up` to serve them over HTTPS with the image's self-signed
   certificate; the browser will then ask you to accept it.
2. Choose **Selkies Low Latency Desktop** (WebRTC, best quality). If it does not connect
   from your network, use **Apache Guacamole Desktop (VNC)** instead. A native VNC client
   can connect to the `raw VNC` address from `./launch.sh status`.
3. The desktop account is `user` with password `password`. Open a terminal and run
   `passwd` to change it.

## 4. Start Slicer

Double-click **3D Slicer** on the desktop, or run `sandbox-slicer` in a terminal.

Nothing needs to be enabled by hand. About a second after the main window appears,
`~/.slicerrc.py` starts slicer-skill's MCP server inside Slicer. Confirm it in Slicer's
Python console (View, Python Console), which shows:

```
  MCP server: http://localhost:2026/mcp
```

or from a terminal:

```bash
curl -s -X POST localhost:2026/mcp -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 300
```

The server is started with its access-confirmation dialog turned off. That is a deliberate
choice for a throwaway box and is not something to copy onto a workstation.

If you would rather use Slicer's stock WebServer module (for example with the PyPI
`mcp-slicer` bridge): open **Modules, Servers, Web Server**, expand **Advanced**, and you
will find **Slicer API** and **Slicer API exec** already checked. Press **Start server**.

## 5. Open VS Code and configure Zoo Code

1. Double-click **VS Code (Slicer workspace)**, or run `sandbox-code`. It opens
   `~/workspace`, which contains the agent configuration in `.roo/`.
2. Click the **Zoo Code** icon in the activity bar on the left, then the gear icon.
3. Set **API Provider** to **OpenRouter**, paste your OpenRouter API key, and pick a model.

Zoo Code is the maintained successor of Roo Code, which was discontinued in May 2026. It
reads the same `.roo/` files.

## 6. Compliance settings (do not skip)

**In Zoo Code**, under the OpenRouter provider settings:

- Check **Use custom base URL** and enter exactly:

  ```
  https://us.openrouter.ai/api/v1
  ```

  Requests to this endpoint are decrypted in the US and routed only to US-operated
  providers. It requires an OpenRouter **Business or Enterprise** plan. A `404` for a model
  means no US provider serves it; choose another model rather than removing the base URL.

**In your OpenRouter account** at <https://openrouter.ai/settings>:

- **Observability, Input & Output Logging: off.** This is the prompt logging switch.
- **Privacy, "Enable OpenRouter use of inputs/outputs" (the 1% discount): off.**
- Consider enforcing in-region routing on the API key itself with a Guardrail, so the
  restriction holds even if a client is misconfigured.

`launch.sh` only rents hosts with `geolocation in [US]`, so the machine that holds your code
and data is in the US as well. Do not load identifiable patient data onto a rented
community host regardless of these settings.

## 7. Check that the agent can reach Slicer

In Zoo Code open the **MCP Servers** panel. `slicer` and `slicer-skill-search` should both
show as connected (`slicer` only connects while Slicer is running; use the refresh button
after starting Slicer). Then try:

> Load the MRHead sample data, show it in the 3D view with volume rendering, and take a
> screenshot to confirm it worked.

The rules file `~/workspace/.roo/rules/slicer-skill.md` tells the agent to consult
`~/workspace/slicer-skill/SKILL.md` for all Slicer programming. The default install is the
skill's `lightweight` mode (about 1 GB). For every extension's source locally, launch with
`SANDBOX_SKILL_MODE=full ./launch.sh up` (about 15 GB and 20 more minutes).

## 8. Tear down

```bash
./launch.sh stop        # pause GPU billing, keep the disk (storage is still billed)
./launch.sh start       # resume; ports may change, run ./launch.sh status
./launch.sh destroy     # delete the instance and everything on it
```

Push anything worth keeping to a git remote first. After `destroy`, run
`vastai show instances` and confirm the list is empty.

## Troubleshooting

| Symptom | Check |
|---|---|
| `up` finds no offers | `SANDBOX_MAX_PRICE=1.00 ./launch.sh offers`, or widen `SANDBOX_GEO` |
| Stuck before `running` for 20 min | Bad host. `./launch.sh destroy -y` and run `up` again |
| Setup reported `SANDBOX-FAILED` | `./launch.sh ssh`, read `/var/log/slicer-sandbox.log`, fix, then `sudo bash remote-setup.sh` again; every step is safe to repeat |
| Slicer 3D view is slow | Run `glxinfo -B` in a desktop terminal. If the renderer is `llvmpipe`, that desktop session is not using the GPU for OpenGL |
| VS Code will not start | Use `sandbox-code`; plain `code` needs `--no-sandbox` inside a container |
| Testing script changes before they are on `main` | `SANDBOX_PROVISION_URL=<raw URL of your branch> ./launch.sh up` |
