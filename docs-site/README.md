# docs-site

The public documentation site for Manthana — [Astro](https://astro.build) +
[Starlight](https://starlight.astro.build), built to a plain directory of static
files (`dist/`) that is served from S3 + CloudFront. **There is no Node server at
runtime**: every page is prerendered HTML and search is a client-side Pagefind
index built at deploy time.

This is a separate project from `web/` (the org wiki client, a Next.js app that
talks to a running server). The docs build and deploy independently.

## The content lives in `../docs`, not here

`docs/` at the repo root is the single source of truth. `npm run build` runs
`scripts/sync-docs.mjs` first, which copies each **public** page into
`src/content/docs/` and, on the way through:

- lifts the leading `# H1` into the frontmatter `title` (Starlight renders the
  title itself),
- derives a `description` for `<meta>`, Open Graph, and the search index,
- rewrites every relative `.md` link to its site route, and every link that
  points at a repo file (`LICENSE`, `docker-compose.yml`, `deploy/…`) to GitHub.

`src/content/docs/` is generated and gitignored. **Never edit it** — edit
`../docs` and rebuild. If you add a page to `docs/`, add it to `PAGES` in
`scripts/sync-docs.mjs` and to the `sidebar` in `astro.config.mjs`.

Pages deliberately **not** published: `docs/aws-infrastructure.md`,
`docs/DEMO.md`, `docs/report/**`, and everything in `spec/`. They are internal.
`docs/deploy.md` and `docs/onboarding.md` are routing stubs whose paths are
printed by `install.sh` and the server, so they are published (at `/deploy/` and
`/onboarding/`) but get no sidebar entry.

## Run it locally

```bash
cd docs-site
npm ci
npm run dev            # http://localhost:4321 — sync + hot reload
```

## Build

```bash
npm ci
npm run build          # -> docs-site/dist/
npm run check-links    # verifies every internal link and #anchor in dist/
```

Serve the built output the way production does, with a dumb static file server:

```bash
npx serve dist         # or: cd dist && python3 -m http.server 8099
```

## Where it deploys

`docs-site/dist/` is the artefact. Upload its contents to the docs bucket and
invalidate CloudFront:

```bash
aws s3 sync docs-site/dist/ s3://<docs-bucket>/ --delete
aws cloudfront create-invalidation --distribution-id <id> --paths '/*'
```

Two settings the distribution needs, because the site uses directory-style URLs
(`/reference/environment/` → `reference/environment/index.html`):

- **Default root object** `index.html`.
- A **CloudFront Function / origin-request rewrite** appending `index.html` to
  any request path ending in `/`, or use an S3 *website* origin, which does that
  itself. Without one of the two, deep links 404.
- `dist/404.html` is the custom error page for 404s.

The canonical hostname is set in `astro.config.mjs` (`site:`) and feeds the
sitemap and canonical tags — change it there if the domain changes.

## Theme

The docs use the light Marginalia palette and font families from
`../docs/brand/tokens.json`. The paper texture, mark and cover print come from
the marketing site in `../site/`. Spectral, Source Sans 3 and IBM Plex Mono
are bundled with the static site.

Edit the handbook landing in `src/home/index.mdx`. The redirect map in
`astro.config.mjs` keeps the old marketing URLs and `/docs/` working on static
hosts. Starlight builds the Pagefind search index alongside the guides.
