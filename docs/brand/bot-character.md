# The Manthana coworker

**Use an abstract character.** Give two ink strokes a recognizable way of attending, turning and coming to rest. A face invites people to read a smile as confidence or an eye as surveillance. A pair of editorial marks can instead point to the exact place where someone's help is needed. Its personality is patient, precise and willing to be corrected. A tired reviewer should be able to leave a proposal overnight without an avatar looking back at them expectantly.

## Draw the master

Start on a 24 × 24 artboard. Draw an open elbow from (5,13) to (5,6) to (13,6) to (16,9). Duplicate and rotate 180° about (12,12). Use a 2.5-unit stroke, flat terminals and slightly softened joins. Keep the central 4 × 4 square empty. The upper-left and lower-right strokes have equal weight. Their opposed positions carry the idea of churning. A solitary elbow in the margin can point to a citation, while the paired elbows always identify the coworker. “Paired elbows” is a drawing instruction, not a second product name.

Use the master in indigo on paper or paper on indigo. Small optical master at 16 px: snap to the pixel grid, use 2 px strokes, simplify the diagonal to a short step and preserve at least 2 px between shapes. Test alongside human initials in a dense thread. Keep the same outer silhouette through all expressions. Status changes happen in the message body or beside the avatar, so it remains possible to identify the author in yesterday’s transcript.

## Expression sheet

The mark describes reported software state. Trigger a new pose on an actual run, proposal or write event. A waiting network request cannot mean “Done”. The static pose, icon and visible phrase are sufficient when motion is off.

| State and trigger | Motion of the two strokes | Static companion and label | Leaves state when… |
|---|---|---|---|
| Idle · ready for a mention | Balanced master, entirely still | Neutral nameplate “Manthana · Bot” | A person invokes it |
| Listening · invocation acknowledged | Elbows open outward 1 unit in 180 ms, then hold | Open ends facing the request, “Request received” | The run starts or is cancelled |
| Thinking / churning · finding evidence | Turn both strokes 12° around the empty centre, reverse, settle. One 1,200 ms cycle, at most twice | Offset elbows, citation glyph, “Checking sources” | A source result, plan, failure or cancellation arrives |
| Working in sandbox · executing code | Keep outer elbows level. A short horizontal stroke advances one step per reported milestone in 180 ms | Terminal prompt glyph beside mark, “Running in sandbox” plus last real step | Worker reports completion, pause or failure |
| Wants to learn · correction becomes proposal | Upper elbow extends toward the draft in 180 ms and holds | Open margin bracket and pencil, “Manthana wants to learn” with reviewer and draft status | Reviewer accepts, edits or rejects. Editing leaves it pending |
| Needs approval · exact external write awaits consent | Elbows stop apart in 100 ms | Outlined stop bar, “Approval needed”, target and expiry | Named approver authorizes the payload, declines, or it expires |
| Done · durable result available | Return to level in 320 ms, then stop | Check and “Table ready · v2”, or “Edit accepted · r8” only after acceptance | Persists in transcript as a receipt |
| Error · run or save fails | End the current motion. Leave a visible gap in the step line | Broken line and “Run stopped”, last successful step and recovery action | A new attempt starts or user dismisses |

Listening acknowledges the submitted message. It implies neither microphone access nor monitoring the channel. A run and a learn card can coexist. Attach each label to its own object. An approval request blocks only the operation it describes. Cancellation reads “Stopped by Mira”. An elapsed approval reads “Approval expired”; request a fresh review before retrying. Amber is reserved for a reviewed wiki claim. A successful sandbox run gets a check in the success color.

## Where the character lives

| Surface | Production rule |
|---|---|
| Slack | Upload one opaque 1024 × 1024 sRGB PNG with paper strokes on fixed indigo `#383E91`. Centre the drawing inside the middle 72% of the square with clear corners. Test actual renderings at 20, 32 and 48 px in both Slack themes. Use the static owner avatar throughout a thread. Slack’s native app label and the message text carry identity and state. Put controls and a plain-text fallback in the message. Slack accepts square app icons from 512 to 2000 px. [Slack icon specification](https://docs.slack.dev/reference/methods/apps.icon.set) |
| Web and app launchers | SVG master and 16/32/48 px favicon optical exports. Opaque 180 px touch icon, 192/512 px PWA icons and 1024 px master. Supply separate maskable PNGs with critical ink inside a centre circle of radius 40% of image width. Let each OS mask the square. No words or live status on the launcher. |
| Wiki and docs | Use a 20–24 px mark only when Manthana authored a draft or a run. Give the human reviewer their own byline, e.g. “Proposed by Manthana · Accepted by Mira”. Do not sign the accepted paragraph with the bot's avatar alone. |
| Room and Room TV | Show bot tile, explicit “Bot” and work name on the roster. On TV privilege the artifact. Keep a single static attribution and version in the footer. Suppress private work names, preview images and unfurls when the room lacks access. |
| Notifications | Name the run or proposal and its next action when the audience permits. Coalesce work updates into one thread reply. Opt-in digests have a cadence and unsubscribe control. A static neutral link suffices for restricted results. |

## A family of persistent bots

A team might have “Cutoff audit” and “Docs gardener” in the same room for months. Each keeps its name and tile across threads, runs and TVs. Use one construction system for every workspace. Reserve the exact default paired elbows on `#383E91` and the display name “Manthana” for the product identity.

1. On creation, take SHA-256 of the UTF-8 string `tenant-uuid/bot-uuid/v1` using canonical lowercase UUIDs. Read digest bytes as unsigned integers, zero-indexed. Byte 0 modulo 6 chooses a fixed field from the list below. Never encode access level, cost or status in the field.
2. Draw a single 2-unit margin elbow anchored at the lower left of the 24-unit tile. Byte 1 modulo 4 selects the central figure (parallel bars, open diamond, arch, stepped line). Byte 2 modulo 4 chooses a quarter-turn of that figure. Byte 3 modulo 2 chooses a short top-edge tick or a right-edge tick. Use paper ink throughout and preserve 2 units between strokes. Freeze the parameters with generator version 1 so renaming a bot preserves its face.
3. For a room that gets similar silhouettes, compare visible figures at 20 px, including rotationally symmetric variants. Assign a different centre figure or edge tick from the same vocabulary to the newer tile and persist the override. In a crowded roster put the unique handle next to the name. When duplicate display names occur, show the creator or room and stable handle in search and mentions. Infinite uniqueness comes from the handle.
4. Example assignments for art review: **Cutoff audit** on teal with parallel bars and a top tick; **Docs gardener** on plum with an arch and a right tick. Both use the same text labels and state companions as the default bot. In Slack, where the posting app owns the avatar, prefix delegated output with “Cutoff audit · Bot, via Manthana”. A custom bot cannot visually stand in for a human, the default app or an approver.

| Field | Indigo-slate | Teal | Plum | Graphite | Pine | Mulberry |
|---|---|---|---|---|---|---|
| sRGB | `#393F73` | `#26565A` | `#5A3D66` | `#484D52` | `#315140` | `#62434F` |
| Paper ink `#FFFEFA` contrast | 9.76∶1 | 8.12∶1 | 9.07∶1 | 8.46∶1 | 8.74∶1 | 8.55∶1 |

## The voice in a thread

Examples use an invented Release room in which all participants can read the cited checklist. The reader should hear one careful colleague, even as the speaker changes between people and bots.

| Moment | Example |
|---|---|
| Answer with a limit | “The checklist says Thursday [1]. It doesn’t specify a time. Mira, which cutoff does Release use?” |
| Sandbox execution | “I’m checking the 12 rows in the release table as Ivo. Step 1 of 2 · Read the timestamps.” Only show a total if the plan has one. |
| Learn card | “Manthana wants to learn — Draft for *Release cutoff*: ‘Submit by Thursday, 16:00 UTC.’ Source: Mira’s correction in this thread. Reviewer: Mira. Review proposed edit.” |
| Revision receipt | “Mira accepted the edit. *Release cutoff*, revision 8 · View change.” |
| Later reply | “Thursday, 16:00 UTC. [1] Release cutoff, revision 8.” Attach the source at the claim, with an accessible source name. |
| Scoped write approval | “Ivo, approve adding ‘Cutoff audit v2’ to the Release tracker as your account? One row. Review the row and destination. Expires at 16:15 UTC.” Offer “Approve this row” and “Decline”. Changing any field or actor invalidates the request. |
| Run result | “Cutoff audit · Table · v2 is ready. Two of 12 entries arrived after cutoff. Open table.” |
| Failure in authorized view | “I read the timestamps. The table save failed. Retry save.” Offer this action only if saving that result alone is safe to retry. |
| Restricted result in shared chat | “View in Manthana”. Use a generic link preview with no source title, person, count or snippet. Recheck access after the click. |

## Accessible performance

Use the bot’s name as the accessible name only when the adjacent byline is absent. Otherwise hide the drawing from assistive technology. For a completed run, announce one polite live-region message with the result and version. Avoid announcing ticks, loops and token-by-token output. Move focus into a review dialog only on a person's activation. Return it to the initiating control or the resulting revision receipt. Keep actions keyboard reachable with 44 px touch targets. Put the reviewer, target and consequence in text before the approval button.

Reduced motion swaps immediately to the static companion in each row. Forced-color mode uses currentColor outline glyphs with text; pose, shape and words survive grayscale. TV motion ends after the transition. Verify idle, review and error at 16/20/32 px and with animation disabled. Ask a tester which state needs their decision and who authored the last change.

[Brand book](brand-book.md) · [Export inventory and motion storyboard](asset-plan.md)
