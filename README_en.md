# AI Desktop Monitor

A floating Windows dashboard for Claude Code and ChatGPT / Codex quotas, Bluetooth battery levels, AI relay metrics, and remote server resources.

[简体中文](README.md) | English

![Expanded dashboard with AIHub selected by default](assets/aihub-view.png)

## Capsule and activity indicators

The two-row capsule summarizes quotas, battery levels, GPU memory, and server CPU usage. Click it to expand the dashboard. Click the main group name below the capsule to open its quality status.

| Local task activity | Border |
| --- | --- |
| Idle | Green |
| Claude Code running | Orange |
| Codex running | Fluorescent yellow |
| Antigravity running | Yellow |
| Two or more tools running tasks | Red |

![Idle capsule with a green border](assets/capsule-idle.png)

![Claude Code activity with an orange border](assets/capsule-claude.png)

![Codex activity](assets/capsule-view.png)

![Concurrent Claude Code and Codex activity](assets/capsule-both.png)

Activity detection reads local session state. Older Claude Code sessions fall back to a bounded log tail. Quota polling runs separately. Antigravity counts toward the border color only while its local task service reports an active task. Border colors are configurable.

## Quotas and battery levels

- Separate Claude Code and ChatGPT / Codex quota cards with plan, remaining allowance, reset countdown, trends, and exhaustion estimates based on local samples.
- The capsule shows Gemini’s five-hour and weekly Antigravity limits. The expanded dashboard shows both Gemini and Claude/GPT limits with individual reset countdowns. One chart plots both unfilled weekly remaining-quota curves against each pool’s own reset cycle. The descending gray dashed line marks a steady usage pace. Change the quota polling interval in Preferences → Refresh Frequency. It defaults to 300 seconds, and changes apply when saved.
- Prediction text follows the corresponding progress bar color.
- Reads local login files and supports credentials managed by CC Switch. Claude Desktop and Claude Code can have different login states, so sign in to Claude Code first.
- Retains the last successful quota reading during network failures, shows the failure, and backs off retries.
- Shows two Bluetooth rows with scrolling for additional devices. An asterisk marks a standby device with its latest available battery reading.
- After a monitor change, remote desktop reconnection or unlock, the widget checks Windows DPI against Qt's device pixel ratio. It compensates temporarily for a mismatch and removes the correction when the values agree. The saved zoom reflects your preference.
- The AIHub summary shows the configured mode and candidate pool while live data loads. An unknown call count is displayed separately from a confirmed zero.

## AI relay monitoring

AIHub opens by default and displays provider multipliers, cache ratios, success rates, and review status. Automatic thresholds and manual selection are supported.

Use **排序** in the AIHub header to change ranking weights or sort by corrected 1h multiplier. Apply saves the preferences locally and reranks the current data. The leaderboard and top-ten candidate pool share the order. Hover over a provider name to inspect the score and price source.

![Example AIHub custom ranking weights across four time windows](assets/aihub-ranking-weights.png)

The screenshot shows custom values. Set each metric independently for 1h, 6h, 1d (24h) and 7d. Weights range from 0 to 100, while TTFT can reach 200. Legacy all-sample and first-token weights are added per window and saved as one TTFT weight, so reopening settings does not add them again. Default weights per window are 19 for nominal multiplier, 12 for effective input price per million tokens, 39 for TTFT, 0 for cache hits, 3 for success and 38 for tokens per second. TTFT measures the time until the first response content. For a selected model, the ranking prefers its same-source first-token data. Aggregate snapshots remain supported through the site's trimmed all-sample value and ordinary average.

A missing cell uses the arithmetic mean of available raw values for that group, model and metric, including zero. Metrics with no data score zero unless an input price estimate is available. TPS reaches full credit at 40 and is omitted for image models. The score is the weighted mean across enabled cells. Site verification is displayed separately.

AIHub opens with effective input prices per million tokens. Click the underlined dark-blue header to toggle between effective price and multiplier. Both use the mean of the available reported-to-reference ratios across the four windows for the same provider and model. A correction factor above 1 is marked with an underline. The 1h price shows three decimal places and the other windows show two. Effective prices have their own configurable color range.

![AIHub metrics](assets/aihub-detail.png)

![AIHub provider filters](assets/aihub-filter.png)

The provider history covers the last seven days in 30-minute intervals.

The lower-right square shows the latest manual or automatic drawing test completed for the current account and group across all models. Hover for the actual model and completion time in Beijing. AIHub settings provide independent map and skeleton thresholds (defaults 75 and 80). Both accept 0–100 points with one decimal place. A score equal to the threshold passes. The two controls in IQ history preview the results without saving settings. Green means passed, orange means partial or inconclusive, and red means failed. Missing or archived results appear gray. After six hours, a tooltip marks the coverage window as elapsed and the square retains its verdict color. Automatic routing checks the target model and its own validity period separately. Fingerprints use the requested fingerprint model.

Automatic probe cadence follows proxy calls for the selected CC Switch provider and app type. By default, fewer than five calls in ten minutes is low activity, with a main-group fingerprint check every 30 minutes. Five or more calls is normal activity, with checks every 10 minutes. The default high-frequency threshold is 20 calls in ten minutes, with checks every five minutes. Main-group drawing checks are scheduled every 60, 30, and 10 minutes for low, normal, and high activity, with due drawing items maintained on their own schedule. Thirty minutes without calls and with no in-flight request pauses automatic probing. In high activity, a verified standby is maintained on its own schedule. New standbys must pass fingerprint, map, and skeleton checks. Standby validity is bounded by the freshness of its component evidence and recent passing drawing evidence, and routing rechecks eligibility before switching. Patrol fingerprint results have a separate 30-minute default validity.

A fingerprint check runs three parallel [Dubias](https://lm.ikale.io/docs/en/sdk/api/) requests. Missing samples may be retried once. The selected fingerprint model also supplies the default high-frequency main drawing model. Other drawings use the configured regular model. Manual checks suggest missing items, accept an explicit selection and take priority over queued automatic tasks. The local reference bank checks for updates on first use after six hours.

Manual checks queue in click order ahead of automatic scans. Duplicate requests with the same target, items, and model merge. Main-key and test-key tasks can run concurrently, with at most one task for each key in a scheduling batch. Settings changes take effect after the active check. A change of account or test key requires selecting queued targets again. Exit from the widget or tray closes immediately and clears the pending queue. Requests already sent may still be billed.

The provider marker shows a confidence-colored ✓, a red × for a mismatch, an orange ? for inconclusive evidence, or a gray – for missing results. One confirmed mismatch or one below-threshold drawing disqualifies the group immediately. After ten minutes, failed items may be retested independently. A drawing execution error can receive one correction and scoring errors up to two further reviews. An inconclusive main check can reuse a valid passing drawing. In an emergency with no fully qualified standby, the scheduler may use a group with a valid matching fingerprint, one recent passing drawing and no explicit failures.

Automatic checks use the selected candidate pool. A candidate needs valid passing fingerprint, map, and skeleton evidence plus a recent passing drawing record with a usable image to qualify as a standby. Standby maintenance and emergency routing prefer the lowest effective multiplier among qualified groups, using leaderboard order to break ties. Normal switching also rechecks pool membership, exclusions, model permission, key binding, evidence freshness, cooldown, and the default 15% minimum reduction in corrected 1h input price for the same reference model. The switch log records both prices, the observation window, and the calculated reduction. A confirmed main-group failure or unstable CC Switch health triggers an urgent recheck of standby eligibility and bypasses normal cooldown and the improvement threshold. A patrol fingerprint result expires after 30 minutes by default. Standby maintenance and high-frequency checks follow their configured schedules.

Drawing requests use 1h TTFT and TPS for the initial timeout. Streaming output can extend the deadline to 60 seconds after the last text chunk, up to 480 seconds for a map or 720 seconds for a skeleton. Keepalive and reasoning events do not extend the deadline.

The monitor checks CC Switch health every 30 seconds while idle and every five seconds while active by default. Its health helper returns a two-second interval during the error-recovery window. This watchdog runs independently of the probe schedule.

Disabled mode allows manual checks. Patrol mode checks the selected non-main groups with a separate test key, starting with untested groups and then the oldest results. A shared key limits checks to its current binding. Observe mode records recommendations. Automatic mode can switch after rechecking eligibility, even while the main key is busy. The independent proxy health monitor requires a recent failure plus either six consecutive failures spanning at least ten seconds or sustained failures across both windows.

Checks incur API charges. The default local estimate reserves $0.05 per request, with a daily limit of 48 rounds and a $1 estimated budget. Setting either limit to zero removes that limit. The AIHub Probe Cost page separates estimated local request costs from actual account-bill entries matched by anonymized key, group, model, and time. Ambiguous charges remain unassigned, and potentially mixed main-key business usage is not allocated to probes. The billing read is read-only, runs in the background, and uses a five-minute cache.

![AIHub test history](assets/aihub-history.png)

The red button at the top left of the history timeline switches the main key to the selected provider group and displays the result after checking the server binding. Excluded groups cannot be selected for this action. Hover over the title for the time range and a guide to the three rows. Click a map or skeleton preview to see the full image. Historical metrics use compressed local SQLite storage. The drawing details show the fingerprint verdict and confidence when available.

![Scored world map and skeleton results with account and run details cropped out](assets/aihub-drawing-results.png)

Square displays selected groups and models with pricing multipliers, output prices, speed, time to first token, latency, and success rate.

![Square dashboard](assets/square-view.png)

![Square selection](assets/square-filter.png)

Metrics come from the respective services. Older market screenshots retain public provider names. The new ranking screenshot shows example weights, and the drawing screenshot is cropped to the scored images.

## Servers and history

SSH collectors report GPU memory, power, utilization, and host CPU, RAM, and disk metrics. Local SQLite history supports a GPU occupancy timeline.

On supported Windows hosts, CPU usage comes from busy-time deltas summed across the logical processors. A persistent sampler reads the counters every two seconds by default and checks processor coverage. The capsule rounds to a whole percentage. Hover for one decimal place.

![GPU occupancy history with an example username](assets/gpu-hist-view.png)

Collectors reuse SSH connections, batch process-owner queries, and reconnect after failures. The UI reuses rows and activity detection reads incremental log updates. A process lock prevents duplicate widget instances.

## Install and run

Requires Windows 10 / 11 and Python 3.10 or newer. The Windows regression suite runs on Python 3.13. Battery availability depends on the properties exposed by each device to Windows. Remote GPU monitoring requires `nvidia-smi`, and Linux host monitoring requires `python3`.

```powershell
git clone https://github.com/Tison6/codex-usage-floating-widget.git
cd codex-usage-floating-widget
python -m pip install -r requirements.txt
python main.py
```

Use `run.bat` or `run_silent.vbs` for background startup and `run_debug.bat` for startup diagnostics. Preferences are available from the context menu, including Windows autostart.

Fingerprint sampling goes directly to your configured model provider. Dubias supplies only the reference data, which the app caches under `%LOCALAPPDATA%\DesktopBatteryCodexWidget\lmfpd`. The app checks for an update on the first fingerprint run after six hours and keeps the cached reference if the refresh fails.

## Local configuration

Copy `config.example.json` to `config.json` and fill in the services you need. Example hosts and accounts are placeholders.

| Key | Purpose |
| --- | --- |
| `auth_file_path` | Codex login file, defaults to `~/.codex/auth.json` |
| `claude_auth_file_path` | Claude Code login file, defaults to `~/.claude/.credentials.json` |
| `square_api_key` | Square API key, with local CC Switch fallback when empty |
| `aihub_email` / `aihub_password` | AIHub credentials |
| `servers` | Windows CPU host connections |
| `gpu_servers` | Linux GPU host connections used by both GPU and host collectors |
| `gpu_db_path` | GPU history path, defaults to `data/gpu_history.db` inside the project |
| `log_level` | Minimum severity in the application log. Defaults to `INFO` |
| `scale` | UI scale |
| `bt_interval_sec` / `codex_interval_sec` / `claude_interval_sec` | Battery and quota polling intervals |

GPU entries use `id`, `name`, `ip`, `port`, `user`, and `key_path`. Windows host entries use `id`, `name`, `host`, `port`, `user`, and `password`. SSH key paths support `~`. The capsule currently summarizes fixed server IDs, so check its mappings when changing IDs.

An optional local `data/user_mapping.json` maps system usernames to display aliases.

## Application log

Right-click the system tray icon and open the application log menu (运行日志). You can open `widget.log` or set its minimum severity from `DEBUG` through `CRITICAL`. Changes are saved and apply immediately to new entries.

Entries include Beijing time, severity, and source. IQ drawing and image-review request failures include the stage, model, protocol, error code, elapsed time, and available HTTP status and request ID. Request bodies, response bodies, and images are excluded from these request entries. The log rotates at about 2 MiB and keeps up to three backups.

## Local data and screenshots

`.gitignore` excludes `config.json`, `data/`, databases, logs, and private-key files. Quota history, server records, and login credentials stay on the local machine. Personal task usernames in the screenshots have been replaced with `User A`. Device models and provider names are retained. PNG files have been re-encoded without source metadata.

The public history was rebuilt from the sanitized current tree on 2026-11-27. Previously exposed credentials still require rotation. Old clones, forks, and GitHub cached views may retain earlier content.

Enable local checks with `git config core.hooksPath .githooks`. Run `python scripts/check_public_content.py --all` before publishing. GitHub Actions also checks tracked files. Review screenshots manually and keep real credentials in ignored local configuration. Hooks can be bypassed and CI runs after a push, so rotate any credential that is accidentally published.

## License

[MIT](LICENSE)
