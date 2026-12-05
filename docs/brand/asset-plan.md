# Manthana asset plan

**Art direction · Marginalia.** Build the public demo around a sentence with a history. The viewer sees a teammate supply a missing time, a person review it, and a later answer cite the revision. The supporting assets reuse the same paper, ink, elbow and citation. This is a production brief. All filenames below are proposed export names.

## Identity and product kit

| Asset and use | How to make it | Master → deliveries |
|---|---|---|
| Primary lockup · site header, docs masthead, About, contributor kit | Pair the master elbows with “Manthana” set in Spectral Medium. Optically tighten the “th” and balance the first capital against the mark. Keep one elbow-height of clear space. Convert the approved wordmark to paths and retain an editable source. | Horizontal SVG, 208 × 48 design box; use at ≥104 px wide. Separate wordmark-only 164 × 40 SVG, mark-only 24 × 24 SVG, one-color positive/reverse, light/dark lockups and transparent 2× PNG exports. |
| Small mark, favicon and launchers · tabs, bookmarks, installs | Pixel-fit the small master, use fixed indigo tile where the host controls its background. Inspect square, circle and squircle masks. | SVG favicon and ICO with 16/32/48 px frames; opaque 180 px PNG touch icon, 192/512 px regular and maskable PNG, 1024 px app master. |
| Slack avatar and directory identity | Render the static master on fixed indigo. Keep stroke endpoints inside the safe circle. Pair a fictional display name with “Bot” in demo messages. | 1024 px opaque PNG, QA renders at 20/32/48 px. Directory and threaded-message usage. |
| Bot expressions · thread header, activity, learn cards, approvals | Use the eight poses in the character sheet. Animate two SVG groups with CSS transforms about (12,12). Bind transitions to state events. Use Framer Motion only where already in the bundle. Export transform-only Lottie for a native client that needs it. | 24-unit SVG symbol plus eight named static poses; 16/20/24/32 px optical checks. One lightweight SVG/CSS component spec, eight optional Lottie JSON clips at 48 × 48, 30 fps; static SVG first frame for every state. |
| Persistent bot tiles · picker, room roster, delegated replies | Render the stable seed, centre figure, edge tick and accessible name per the character spec. Render the real seeded tile at notification size. | 24-unit SVG, 20/32/48/96 px PNG as needed, 256 px for a user-bot directory tile. |
| Product and navigation icons · app, docs, filters, TV | Draw a common 24-unit, 2-unit stroke set for article, talk, history, citation, follow, room, TV, cast, thread, sandbox, artifact, version, schedule, approval, visibility and error. Use familiar shapes and visible labels for consequential actions. | SVG symbols at 16/20/24 px, 32/48 px for TV. Both themes via currentColor. Filled variants only for selected controls. |
| Learn card, evidence marker and revision receipt · Slack, web, wiki, digest | Use native components and real text. Anchor the open elbow to the proposed line. Only acceptance adds the amber margin rule, reviewer and revision number. Slack uses native block text, actions and a plain-text fallback. | Responsive DOM and Slack block spec; 320–640 px card, 16/20 px glyph. Reference crops at 720 × 480 px. |
| Room TV frame and artifact thumbnails · room cards, cast picker, wall display | Render title, artifact type, version and room on the TV frame. Make table, chart and app thumbnails from the authorized version. A private link has a neutral tile with no preview. | 16∶9 frame at 1920 × 1080 and 1280 × 720; thumbnails at 320 × 180 and 640 × 360, WebP plus text alternative. TV heading ≥48 px and primary values ≥64 px at 1080p. |
| Diagrams and empty states · docs, wiki, bot setup, empty room | Draw three related SVGs. Two margin strokes face a blank first line for an empty wiki. A cited line connects to a named reply for the learn loop. An artifact sits within a screen outline for an empty TV. Put the next action in real text below. | 160 × 120 and 320 × 240 illustrations; 720 × 320 learn-loop diagram with stacked 320 × 480 version and equivalent ordered list. Ink only, with reviewed amber confined to the accepted node. |
| Editorial illustration · About, project origin or release essay | Commission the original still life below. Overlay the actual SVG mark only in layout. Use as a quiet crop beside text; keep text on its own solid background. | 2400 × 1600 sRGB master, 1200 × 800 and 600 × 400 AVIF/WebP, JPEG fallback. Art-direct a 4∶5 crop for narrow screens. |
| Type assets · site, wiki, docs, self-host distribution | Obtain Spectral Regular/Medium, Source Sans 3 Regular/Semibold and IBM Plex Mono Regular from the font projects. Self-host WOFF2 with license notices. Match fallback metrics; preload only the first-screen pair. Use system fallback for additional scripts until reviewed. | WOFF2 per needed subset/weight or variable range; inspect 13 px metadata and 18 px prose. No baked-in text except logo paths and exported promotional images. |

## Hero · “Release cutoff”

One invented Release room supplies the whole campaign. Ivo asks; Mira owns the checklist; Noor asks later. Their names, the checklist and the table are fixtures. All three may read the source in this example. Describe the source as “[1] Release checklist, r7” before review and “[1] Release cutoff, r8” in the later answer. The accepted article’s source trail includes Mira's correction. Label the scene “Design preview” while it illustrates roadmap behavior.

```text
Release cutoff                       │  Release thread · 3 people
Article    Talk    History           │  Ivo asks when to submit.
                                     │  Mira supplies the time.
Submit by Thursday, 16:00 UTC. [1] ──┘
Accepted by Mira · revision 8           View change
──────────────────────────────────────────────────────────
Later in the thread     Noor asks. The answer cites r8. [1]
```

| Time in a 16 s loop | Visible event | What the viewer should understand |
|---|---|---|
| 0–3 s | Existing article r7 says “Submit by Thursday.” Ivo asks “What time on Thursday?” The bot cites the checklist and flags the gap. | A useful source can have an incomplete answer. |
| 3–6 s | Mira replies “16:00 UTC.” A margin elbow points from her reply to the missing phrase. | A teammate supplies the evidence. |
| 6–9 s | “Manthana wants to learn” shows the exact proposed sentence, source and reviewer. | Draft still pending. No amber. |
| 9–12 s | Mira activates “Accept edit”. Article changes to r8 and shows her name. The revision mark appears beside the sentence. | The human decision changes durable knowledge. |
| 12–16 s | Noor asks “When is cutoff?” The bot answers “Thursday, 16:00 UTC [1].” The citation highlights r8; hold on this readable final frame. | The next authorized answer benefits. |

| Hero delivery | Production recipe | Format, size and placement |
|---|---|---|
| Live product hero | Build original semantic HTML for thread, article, learn card and receipt from a deterministic five-event fixture. Use typed text rendered all at once per turn. Link the two excerpts with the SVG elbow; animate only transform and opacity. Use ordinary names and timestamps in an original layout. Avoid reproducing the Slack shell, logo or screenshots. | Responsive component at 1120 × 610 nominal desktop. Below 720 px use a single reading column. At 320 px the thread sits below its sentence. Landing page and self-hosted demo. |
| Interactive alternate | Give the scene Play/Pause, previous/next step and Replay with accessible names. Hold after one pass by default. Preserve the current event on pause, stop when offscreen and allow reading at any speed. A cited link opens the preview’s source text. | DOM controls, 44 px targets. For reduced motion or no JavaScript, show the accepted article, reviewer, original correction and follow-up as a static transcript. |
| Short video loop | Record the same component and seeded events at 2×, hide the capture pointer and crop to the scene. Use a straight cut from the final held image back to r7. Export closed-caption timing and a transcript of all essential on-screen text. | 16 s, 30 fps, 1920 × 1080 H.264 MP4 and VP9 WebM, muted; 1080 × 1350 reflow for release posts. Deliver a loopable file. Use poster-first playback and a pause control wherever embedded. |
| Poster and low-bandwidth fallback | Render the final HTML frame, select the camera crop with both reviewer and citation visible. Pair it with the same HTML transcript. | 1600 × 900 and 800 × 450 WebP/JPEG, 720 × 900 mobile crop. Video poster, email link, demo index. |

## Screenshot and publishing inventory

Capture real Manthana screens from a repeatable fictitious workspace. Create prototype frames from the same fixture for unshipped screens and mark them visibly. Never use third-party captures as site artwork. Close user menus, use neutral fixture avatars, freeze timestamps, load fonts, turn off motion and capture both themes where supported. Preserve logical reading size when cropping.

| Shot or template | Required evidence and production method | Deliveries and use |
|---|---|---|
| Thread, web / Slack handoff | Capture the web thread with Ivo, Mira and a cited answer. For the public site, pair it with an original text rendering of the fictional Slack exchange. Show the native Slack UI only in a walkthrough where publication is permitted. | 1440 × 960 desktop, 390 × 844 mobile at 2×; 960 × 600 detail. Landing, integration guide and onboarding. |
| Wiki article, Talk and History | Capture three frames with the same page title and revision. Include the citation popover, Mira’s discussion and her accepted edit. | 1440 × 960, plus 800 × 540 cropped excerpts. Wiki feature page and docs. |
| Learn, review and approval | Capture separate draft, reviewed diff and accepted receipt. For external writes show actor, exact destination/payload and expiry on a separate screen. | 900 × 640 per frame; 720 × 480 learn-card crop. Guides, release notes and app help. |
| Run and artifact | Capture a sandbox step, the named Cutoff audit table v2 and a previous-version view. Use actual fixture results with 12 entries and two late rows in the same timezone. | 1440 × 960 and 840 × 560 detail. Agent feature page, docs and launch demos. |
| Persistent bot, room and TV | Capture a custom bot picker, a room feed and an authorized cast. Include a neutral restricted-link example in docs. | 1200 × 800 room and picker, 1920 × 1080 TV, 390 × 844 mobile room. Collaboration guide and feature page. |
| Administration, onboarding and daily use | Capture a synthetic connection flow, scope label, approval receipt, page-follow control and opt-in digest. Revoke the fixture connection to illustrate recovery in a separate frame. | 1280 × 800 and 800 × 540 crops. Self-host guide, permissions guide and digest setup. |
| Social preview family | Render title, small lockup and one original revision line in server-side SVG/HTML, then rasterize. Variants for home, release, public docs article and guide. For private links use a generic product-only preview before any metadata lookup. | 1200 × 630 PNG for OG and 1200 × 600 for large-card crops. Keep essential text within the central 960 × 420. |
| Contributor and presentation kit | Use the approved lockup, fonts and one fixture screenshot. Compose a README banner, release title slide and simple one-color community badge. Include editable vector and text alternatives. | 1280 × 320 SVG/PNG, 1920 × 1080 slide and 88 × 31 SVG badge. Repo, self-host workshops and talks. |

**Exact raster-generation prompt for the editorial still.** This is the one authored raster scene. Icons, text-bearing screenshots, share cards, thumbnails, posters and the hero film are deterministic exports of original vectors, fixtures or DOM. Their words and revision states must survive export verbatim.

> Photograph an original tabletop still life for an editorial essay about a team recording what it learned. Landscape 3:2 frame. Two slim bent strips of deep indigo paper rest at opposing angles on a warm ivory sheet. Their lifted ends cast short natural shadows around a small empty square. Show the cut fibre at one edge, a slight curl, and one faint pencil guideline. Compose the objects in the right half with broad uninterrupted ivory space to the left. Soft north-window light, restrained contrast, overhead camera, realistic matte paper, quiet contemporary book design. The only materials are paper and graphite. No lettering, symbols, hands, faces, religious imagery, logos, screens or watermark.

Suggested alt text when the photograph carries the origin story: “Two bent strips of indigo paper turn around an empty square.” Use an empty alt when it only accompanies an already complete description. No generated video is required; the product film is a frame-accurate recording of the coded hero.

**Exact prompts for raster exports.** If an AI production tool runs the exports, give it the approved source assets and the relevant instruction below. These prompts direct rendering or capture so that text, permissions and mark geometry remain exact.

| Source | Production prompt |
|---|---|
| Approved SVGs | “Render the supplied Manthana vector masters to the PNG and ICO dimensions in the identity kit. Use the supplied small optical master at 16 and 32 px. Preserve the SVG paths, safe areas, sRGB fills and specified transparency. Produce one file per listed delivery.” |
| Product, card and artifact fixtures | “Open the supplied synthetic Release workspace at the stated viewport and theme. Load its fonts, freeze its clock, disable motion and capture the requested state from the screenshot inventory. Crop only as specified. Preserve every name, value, version and visible access label. If the screen is a prototype, retain its Design preview label.” |
| Poster, share cards and publishing kit | “Render the approved templates with their supplied SVG lockup and fixture text. Use the final accepted r8 frame for the poster. Use the product-only template for private previews. Export the dimensions in the publishing inventory and verify the smallest crop still includes the complete title.” |
| Hero video | “Record the supplied coded Release cutoff demo at 30 fps using its five events at 0, 3, 6, 9 and 12 seconds. Hold the cited r8 answer through second 16. Preserve the text and exact event order. Export the 16:9 and 4:5 compositions, muted, with the supplied caption track. Use a straight cut for the loop and the final held frame as the poster.” |

**Order of production.** Approve the monochrome 16 px mark and one typeset wiki column first. Next compare the learn card with the write-approval card at mobile size. Then produce the hero, its reduced-motion alternative and the first real screenshots. Derive video, poster and OG variants from that approved scene. Before delivery, inspect avatar masks, Greek/UTC/numeric glyphs, status words at 200% zoom, TV from across a room, neutral private previews and a full no-motion pass.

[Master geometry and expression sheet](bot-character.md) · [Palette and type tokens](tokens.json) · [Reference provenance](moodboard.md)
