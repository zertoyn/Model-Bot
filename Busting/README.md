# Busting — single-GPU model switching

This optional Broker feature serializes inference calls that use one GPU. Each
profile maps one or more AI modules to a start script, an optional stop script,
and the local endpoint exposed by that model. When the next request needs a
different profile, the Broker stops the managed process, starts the new one,
waits for its health endpoint, and only then submits inference.

The Broker's persisted SQLite job queue is the switch buffer: jobs remain
queued while a model is stopping or loading and are restored after a Broker
restart. Jobs are not copied into a second transient queue. The active profile
stays resident until a different configured profile is requested or the Broker
shuts down.

## Safety and fallback

- Disabled Busting, modules without an enabled profile, and profiles with no
  start script use the normal module endpoints without starting a process.
- A configured profile that fails to start or become healthy fails its current
  job explicitly; the Broker does not silently send that request to a possibly
  incorrect model.
- Start/stop scripts run with the Broker account's permissions. Configure only
  scripts you trust. Script stdout/stderr are discarded to avoid leaking keys
  or credentials.
- The manager only terminates the process tree it launched; it does not stop
  unrelated llama.cpp servers.
- A health URL is strongly recommended. Without it, readiness is inferred from
  the script staying alive for two seconds, which is not as reliable.

## Easy setup in the Dashboard

The Dashboard's **Busting** page has a guided form; you do not need to write
profile JSON:

1. Select **Add model** and choose the `.bat`/`.cmd` file from the computer
   where you opened the Dashboard. Uploading copies the file to the private
   `data/admin/busting-scripts/` directory on the Model Bot host; it does not
   execute the file.
2. The form reads the script text and tries to recognize the task, listener
   address, port, and API path. It never runs the script to discover settings.
   A wildcard bind (`0.0.0.0` or `::`) is displayed as `127.0.0.1` for local
   API calls. Confirm the detected values and select the task modules.
3. If the model server runs on another computer, enter that computer's IP or
   hostname and port. Select **Save settings**, then enable Busting. The script
   starts only when a request for one of its assigned modules arrives.

The upload is limited to 64 KiB text `.bat`/`.cmd` files. Scripts execute with
the Broker account's permissions, so upload only files you trust. If a script
depends on files relative to its original folder, change those references to
absolute paths before uploading; the uploaded copy runs from the private
managed-script directory. On Linux, configure `.sh` launchers through the
Control Bot/API or use a local installation rather than uploading a Windows
batch file.

Automatic detection is a convenience, not proof that the service is ready.
Some custom STT/TTS servers use non-standard HTTP routes; keep the API path and
the module's provider configuration consistent with that service. The health
URL is editable and may be left blank for services without a health endpoint.
For Stable Diffusion WebUI/Forge, use
`http://<host>:7860/sdapi/v1/samplers` as the health URL. Forge does not provide
the generic `/health` route by default; an incorrect health URL causes the
Broker to time out startup and terminate the managed script. Also enable
`image_gen` separately in **AI and endpoints** and select the
`stable_diffusion_webui` provider; assigning a Busting profile does not enable
the module.

Older Forge releases may require Python 3.10. If the launcher reports an
unsupported Python version or its existing virtual environment was created
with another Python version, set **Python for BAT** to the compatible
`python.exe` and **New venv for BAT** to a new directory name such as
`venv-modelbot-py310`. The Broker passes these as `PYTHON` and `VENV_DIR` to
the launcher. This creates a separate environment and does not remove the
existing one. Give the first startup enough time to install dependencies;
startup timeout is separate from the image-generation response timeout.

If Forge fails while installing CLIP with `No module named pkg_resources`,
install compatible build tools in the dedicated venv, then install the pinned
CLIP source without build isolation:

```powershell
<venv>\Scripts\python.exe -m pip install "setuptools<81" wheel
<venv>\Scripts\python.exe -m pip install --no-build-isolation https://github.com/openai/CLIP/archive/d50d76daa670286dd6cacf3bcd80b5e4823fc8e1.zip
```

If Forge then fails with `FieldInfo` missing `in_`, its pinned FastAPI version
may be incompatible with the latest Pydantic. Pin Pydantic in that venv:

```powershell
<venv>\Scripts\python.exe -m pip install pydantic==2.8.2
```

Use the venv Python path configured in the Busting profile; do not change the
project's Python environment for these Forge-only compatibility fixes.

The module's **response timeout** is separate from the profile's startup and
shutdown waits. For image generation, set `image_gen.timeout_sec` on the
Dashboard's **ИИ и эндпоинты** page (up to 600 seconds). The Telegram worker
now derives its polling deadline from module timeout/retries plus the configured
Busting start/stop allowance, instead of giving up after a fixed two minutes.

## Example profile config

For API integrations or the Control Bot's advanced editor, a profile uses this
JSON schema:

```json
{
  "enabled": true,
  "profiles": [
    {
      "id": "main-llm",
      "name": "Main text model",
      "modules": ["llm_main", "llm_fallback"],
      "enabled": true,
      "start_script": "C:\\models\\start-main.bat",
      "stop_script": "",
      "endpoint": "http://127.0.0.1:9912/v1",
      "health_url": "http://127.0.0.1:9912/health",
      "model_name": "served-model-id",
      "python_executable": "",
      "venv_dir": "",
      "startup_timeout_sec": 240,
      "shutdown_timeout_sec": 30
    },
    {
      "id": "vision",
      "name": "Vision model",
      "modules": ["media_docs"],
      "enabled": true,
      "start_script": "C:\\models\\start-vision.bat",
      "endpoint": "http://127.0.0.1:9914/v1",
      "health_url": "http://127.0.0.1:9914/health",
      "model_name": "served-vision-model",
      "startup_timeout_sec": 240,
      "shutdown_timeout_sec": 30
    }
  ]
}
```

The endpoint is used as the model's API URL. For OpenAI-compatible backends it
usually ends with `/v1`; for generic HTTP modules it is the endpoint expected
by that module's provider. Model names override the configured model name for
that request only. API keys are inherited from the normal endpoint/module
configuration and remain masked in the UI.

## Script contract

Scripts must start the service in the foreground and remain alive for its
lifetime. Do not use `start`/`start ""` to detach the model process. A
configured stop script is run first; then the manager terminates only the
tracked process tree as a cleanup fallback. Avoid interactive `pause` prompts.
Windows `.bat`/`.cmd`/`.ps1`, Linux `.sh`, and Python `.py` scripts are
supported. A profile can be staged with an empty `start_script`; that profile
is ignored and its modules use normal routing. If a non-empty configured path
does not exist or cannot start, the request fails explicitly instead of
silently switching to another endpoint.

The app's own llama.cpp launcher is independent of Busting. Do not enable both
for the same port/model process.

## Mapping existing local launchers

Assign the main text-model script to `llm_main` (and optionally
`llm_fallback`), the vision launcher to `media_docs`, and the speech-recognition
launcher to `stt`. Use each script's actual local API port in `endpoint` and
`health_url`; do not copy private machine paths into shared examples. For llama
servers, bind to `127.0.0.1` unless remote access is specifically needed and
firewalled. The audio service must expose the API expected by the configured
STT provider; a running process alone does not make incompatible APIs work.
If the speech script is CPU-only, it does not consume GPU memory but can still
be managed as an STT service profile.

Remove interactive `pause` prompts and avoid detached `start` commands so the
Broker can monitor the foreground process. Keep launch scripts local and out of
public source control when they contain personal paths or machine-specific
settings.

Contact: [@zion_fair](https://t.me/zion_fair). Licensed under GPL-3.0-only;
see the project [`LICENSE`](../LICENSE).
