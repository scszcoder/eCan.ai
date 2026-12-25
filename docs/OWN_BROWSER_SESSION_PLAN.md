# Own Browser Session Plan (leaving browser-use 0.x)

**Goal:** real-time chat runs on eCan's own browser session and needs no browser-use (bu) at all.
bu 1.x is used only where an AI works through a page. Then bu 0.x is removed.

**Status (2026-12-24):** steps 0 to 2 done on the dev PC. Nothing in the app uses `StoreBrowser` yet.

## What the code shows

41 of our files import bu 0.x. The chat path needs far less of it than that suggests.

| Chat part | What it takes from the 0.x session |
|---|---|
| Event monitor (`event_monitor.py`) | `cdp_url`, `start`, `cdp_client`, `_cdp_client_root`, `session_manager`, `agent_focus_target_id` |
| 飞鸽 (`feige_chat/`) | `cdp_url`, `session_manager`, `get_or_create_cdp_session`, `get_current_page`, `event_bus` (switch tab), `_cdp_client_root` |
| 拼多多 (`pdd_chat/`) | `cdp_url`, `session_manager`, `get_or_create_cdp_session` |
| Dispatch (`frontdesk_dispatch.py`) | `session_manager`, `event_bus` (open a tab) |
| Reply routing (`ec_tasks/runner.py`) | `cdp_url`, `close` |

- `browser_profile` is read only to find `cdp_url`.
- From the bu `Agent`, the 飞鸽 front desk hook takes only `browser_session`.
- The websocket observers and the monitor's DOM polling already open their own connections with `cdp-use`.
  Both bu versions install the same `cdp-use` 1.4.5; it does not depend on bu.
- The front desk still builds a 0.x `Agent` before its hook runs, and falls through to its AI when the hook
  does not handle an event.
- 千牛 chat does not use a browser, so it is outside this plan.

## Design

One class, `StoreBrowser`, in a new file `agent/ec_skills/store_browser.py`, built on `cdp-use`.

- **Same names as today** for the members in the table, so the chat code mostly stays as it is. The 0.x session
  already has them, so no wrapper around it is needed and both kinds work during the change.
- **One new method**, `open_tab`, replaces the only `event_bus` call the chat path really makes. The 飞鸽 tab switch
  is a fallback for sessions without `get_or_create_cdp_session`; it never runs with either kind.
- **It attaches only.** Starting a browser, profiles, fingerprint and proxy stay in the browser manager.
  Closing a `StoreBrowser` drops the connection and never closes the browser or touches the profile.

Rules it must keep:

1. **One object per front desk.** Locks, caches and monitors are keyed by `id(session)` (39 places) or stored on
   the session. A second object for the same browser would split them, which risks duplicate replies.
2. **One event loop owns the connection.** `cdp-use` handles messages on the loop that called `start()`.
3. **Reconnect in place.** After a dropped connection the object stays the same and re-reads its tabs.
4. **Never hold a new window.** A window started under a waiting debugger blocks the page that opened it
   (seen on 拼多多, 11-01). `StoreBrowser` must not ask Chrome to pause new tabs.
5. **Never bring a tab to the front** unless the caller asks.

## Steps

Each step can ship alone. Steps 2 to 4 sit behind a setting, off by default, so a store can go back to 0.x with
a restart.

### Step 0: Measure first
Count from KEN's logs how often the front desk's AI runs, and for what. This decides step 4.
Record today's reply time and duplicate count as the baseline.
**Result** (KEN's logs, 12-24 09:09 to 12-25 07:16, one gap at the yfk install):
- The front desk's AI ran 3 times, each time because the monitor was not ready 3 s after start. No customer message
  needed it. So step 4 only has to wait for the monitor. The sample is small: check again before step 4.
- 飞鸽 reply time from the two test messages: 24 s and about 10 s. The logs hold too few other 飞鸽 replies.
- **拼多多 answers itself.** 12-24 17:40: 7 replies to one customer in 30 s. The page monitor passed our own
  replies and 拼多多's 机器人已暂停接待 notice on as customer messages, because the websocket observer had ended.
  Fixed: the observer now follows the chat page (`tests/unit/test_pdd_follows_chat_page.py`). The page monitor
  itself still cannot tell who wrote a message; step 2 should give it that.

### Step 1: `StoreBrowser`
Write the class; use `open_tab` in `frontdesk_dispatch.py`.
**Done when:** the same test suite passes against a 0.x session and a `StoreBrowser` on a real Chromium: list
tabs, open, switch, evaluate, survive a dropped connection, leave the browser running on close.
**Result:** done, `tests/unit/test_store_browser.py`, 19 passed. What 0.x does silently on every tab:
- Answers page dialogs (alert, confirm). An open one freezes the tab, so `StoreBrowser` does it too.
- Grants clipboard and notification permission, sets the download folder, attaches to frames. Chat does not need these.

### Step 2: Event monitor
Run the monitor on `StoreBrowser`. `_cdp_client_root` is replaced by a public member.
**Done when:** both kinds of session report the same events on a test page that adds, removes and reorders rows.
**Result:** done, `tests/unit/test_event_monitor_sessions.py`, 9 passed (rows, reordering, captured HTTP responses,
a dropped connection).
- No setting yet: a monitor on one session and replies on the other would split the state keyed by session. The
  setting comes with step 3, where both move together.
- 拼多多's page monitor now drops rows the page lists under 已回复, so it no longer takes our replies for customers.
  It also no longer opens a second chat page, which would sign the first one out.
- The `websocket` and `sse` monitor kinds do not start on either session (`Network.enable` is sent to the browser
  instead of a tab). An old fault; the chat skills use `dom_mutation`. Not fixed.
- HTTP capture does not come back after a dropped connection: its handlers stay on the old client.

### Step 3: 飞鸽, then 拼多多
Move dispatch, page tools and replies, one platform at a time. 飞鸽 goes first because it can be tested on KEN.
**Done when:** on KEN, test messages are answered once each at the baseline speed, including after a tab is closed,
after a dropped connection, and with two stores open. Then a full day with no lost or duplicate reply.
**Status:** code done together with most of step 4, `agent/ec_skills/browser_node/own_session.py`; not run on KEN yet.
- `ECAN_OWN_BROWSER_SESSION=feige_chat,pdd_chat` (run.env) switches the named platforms. Unset, nothing changes.
- A switched front desk builds no bu `Agent`: session, monitors, hooks. An event no hook handles goes back to waiting.
- Tested on a real Chromium (`tests/unit/test_own_session_front_desk.py`): opening the store page, a dropped
  connection, an evicted cache entry, a browser restarted on another port. The session object survives the first three.

### Step 4: Front desk without a bu `Agent`
Stop building the 0.x agent for the front desk. What its AI handled (step 0) becomes a normal LLM call, a hook
rule, or a 1.x run.
**Done when:** a front desk process runs with bu 0.x blocked from import.

**Status:** done in code, not run on KEN. `tests/unit/test_front_desk_without_bu0.py` blocks `browser_use` from import,
loads both chat platforms with their send tools, and runs a front desk on a real Chromium.
- Page and tool actions now live in eCan's own registry, `browser_use_extension/browser_actions.py`. A 0.x agent gets
  the same actions through `bu0_controller()`.
- With the setting on, the browser manager builds no 0.x session.

### Step 5: AI-driven skills to 1.x
One skill at a time, each compared with its 0.x version on result, steps, time and tokens.
`ECAN_BU1_SKILLS` (run.env) names the skills whose browser-use nodes run on 1.x, `*` for all; unset, nothing changes.
Front desks and cloud runs are never moved.

| Gap | Now |
|---|---|
| The export copy failed on 1.x (KEN, 12-25) | Cause found, see below; needs the store's front desk on step 3 |
| Conversation outgrew the AI server's request limit (413) | 1.x uses the server's direct route, as 0.x does |
| eCan's own tools | Offered through a bridge (`agent_tools.py`), on the tab the agent used last. Tools that take a 0.x element index are left out; 1.x does those in Python |
| Existing Chrome, AdsPower, a store browser that is not running | Acquired like a 0.x node's browser; 1.x still sees only its own windows |
| Publishing in a store's browser | Node option "Allow changes", off by default. Skills moved by the setting have it on |
| Allowed/excluded actions | Decide which of eCan's tools it gets. "screenshot" turns vision off. 1.x's own page actions cannot be taken away; excluding one is refused |
| Privacy strategies | Refused. No skill saved on the development PC uses one |
| Cloud runs | Still 0.x: the cloud image has no 1.x |

**Tested:** the real 1.x with a scripted model (`tests/unit/test_engine_v1_live.py`), and with two real models on a local
copy of the export pages: both gave the right answer (deepseek-v4-flash 28 s, glm-5.1 47 s). No real store yet.

### Step 6: Remove 0.x
Move what is left: listing bundles, MCP server, LLM adapters, browser managers, selenium helpers.
**Done when:** nothing imports `browser_use` in the main app, and the 0.x patches and dependency are deleted.

**Status, first half done:** eCan starts, loads its agents and, with both settings on, runs front desks and AI-driven
nodes with `browser_use` blocked from import. Where it is installed, starting eCan no longer loads it.
- `EC_Agent` is no longer a browser-use `Agent`. The 0.x model made at startup and for every agent was never read; gone.
- Removed as unused: `selenium_use/`, `agent/prompts.py`, `cloud_agent_example.py`.
- `tests/unit/test_front_desk_without_bu0.py` fails when another file starts importing it.

**Second half: delete 0.x.** Not before all of these, because each still runs on it today:

| Still on 0.x | What ends it |
|---|---|
| Front desks, while `ECAN_OWN_BROWSER_SESSION` is off by default | Step 3's live test on KEN, a clean week, then on by default |
| AI-driven nodes, while `ECAN_BU1_SKILLS` is empty by default | Each skill compared on a real store, then `*` by default |
| Cloud runs (`cloud_agent`, `passive_agent`) | 1.x in the cloud image |
| Privacy strategies (`privacy_agent`) | A decision: port, or drop. No saved skill seen uses one |
| MCP `in_browser_*` tools in "cdp" mode, `UnifiedBrowserManager`'s session | Port to `StoreBrowser`, or drop. The default mode is webdriver |

Then the patches (`*_patch.py`), `bu0_controller()`, the 0.x adapters in `llm_utils.py`, `lambda_proxy_llm.py` and the
dependency in `requirements*.txt` and `build_config.json` go together.

## The failed 1.x export

It ended after 26 steps and 198 s with a 413 and no file downloaded, after a page command had timed out.
**Cause, reproduced on a local page:** while a 0.x session is connected to the same browser, `window.open` from a
1.x tab hangs that page and the new one stays blank. With no 0.x session, or with a `StoreBrowser`, it opens at once.
So 1.x belongs in a store's browser only once that store's front desk is on its own session.

## Decisions

1. **1.x: bridge or same process?** Recommended: keep the separate process and add a bridge when step 5 needs one.
   Upgrading eCan's `mcp` and `pydantic` to fit 1.x touches the whole app.
2. **Who gets it first?** Recommended: KEN only through step 3, then other customers after a clean week.

## Risks

- **Chat is live.** A mistake here loses customer messages. Hence the setting, one platform at a time.
- **Hidden behaviour in 0.x.** Step 1 found one thing chat relies on (dialogs). KEN's test in step 3 may find more.
- **More connections per browser** while both kinds run. Watch memory and event loop stalls on KEN.

## Separate from this plan

The normal export is slow on bu 0.13.8 because it looks at the export records page before the list appears.
That needs a short wait after navigation in 0.x now, and should not wait for step 5.
