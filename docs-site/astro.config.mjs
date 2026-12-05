// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

import tokens from '../docs/brand/tokens.json' with { type: 'json' };

const { light } = tokens.color;
const declarations = Object.entries(tokens.bindings.starlight.color)
  .map(([property, token]) => `${property}: ${light[token]};`);
for (const [name, family] of Object.entries(tokens.fontFamily)) {
  declarations.push(`--font-${name}: ${family};`);
}

export default defineConfig({
  // Feeds canonical tags and the sitemap, so it must be the hostname the site is
  // actually served from — CloudFront in front of a private S3 bucket, alongside
  // api.latentspaces.in on the same Route53 zone.
  site: 'https://docs.latentspaces.in',
  trailingSlash: 'always',
  build: { format: 'directory' },
  redirects: {
    '/docs/': '/',
    '/product/': 'https://latentspaces.in/#product',
    '/team-wiki/': 'https://latentspaces.in/#wiki',
    '/sources/': '/reference/architecture/',
    '/security/': 'https://latentspaces.in/#trust',
    '/open-source/': 'https://latentspaces.in/#open-source',
    '/roadmap/': 'https://latentspaces.in/#product',
  },
  integrations: [
    starlight({
      title: 'Manthana',
      description:
        'A searchable team wiki built from released Claude Code and Codex sessions.',
      favicon: '/favicon.svg',
      head: [
        { tag: 'style', content: `:root, :root[data-theme] { ${declarations.join(' ')} }` },
        { tag: 'link', attrs: { rel: 'icon', href: '/favicon.ico', sizes: '16x16 32x32 48x48' } },
        { tag: 'link', attrs: { rel: 'apple-touch-icon', href: '/apple-touch-icon.png' } },
      ],
      customCss: ['./src/styles/marginalia.css'],
      // Expressive Code ships a light AND a dark syntax theme by default and
      // picks between them with a `prefers-color-scheme` media query — which
      // would put dark code blocks on this light page for anyone on a dark-mode
      // machine. One theme, no media query, no selector switching.
      expressiveCode: {
        themes: ['github-light'],
        useDarkModeMediaQuery: false,
        themeCssSelector: false,
        // No macOS-style terminal chrome or editor tabs around code blocks —
        // these docs are full of ASCII pipeline diagrams and shell one-liners,
        // and a fake window frame around them is noise the wiki doesn't have.
        defaultProps: { frame: 'none' },
        styleOverrides: {
          borderRadius: '0',
          borderColor: 'var(--border-subtle)',
          codeBackground: 'var(--neutral)',
          codeFontFamily: 'var(--font-mono)',
          frames: { shadowColor: 'transparent' },
        },
      },
      components: {
        Header: './src/components/PublicHeader.astro',
        Hero: './src/components/PublicHero.astro',
        Footer: './src/components/PublicFooter.astro',
        // Light only, deliberately: no toggle, no prefers-color-scheme.
        ThemeProvider: './src/components/LightThemeProvider.astro',
        ThemeSelect: './src/components/Empty.astro',
      },
      pagination: true,
      lastUpdated: false,
      credits: false,
      sidebar: [
        { label: 'Documentation home', link: '/' },
        {
          label: 'Founders & admins',
          items: [
            { label: 'Overview', link: '/founders/' },
            { label: 'Provisioning an org', link: '/founders/provisioning/' },
            { label: 'Privacy & budgets', link: '/founders/privacy-and-budgets/' },
            { label: 'Reading the wiki', link: '/founders/reading-the-wiki/' },
            { label: 'Operating it', link: '/founders/operating/' },
          ],
        },
        {
          label: 'Engineers',
          items: [
            { label: 'Overview', link: '/engineers/' },
            { label: 'What happens to your data', link: '/engineers/your-data/' },
            { label: 'Day to day', link: '/engineers/daily/' },
          ],
        },
        {
          label: 'Solo & independent',
          items: [{ label: 'Running Manthana solo', link: '/solo/' }],
        },
        {
          label: 'Self-hosting',
          items: [
            { label: 'Deploying the server', link: '/self-hosting/' },
            { label: 'The web client', link: '/self-hosting/web-client/' },
            { label: 'Operations', link: '/self-hosting/operations/' },
          ],
        },
        {
          label: 'Reference',
          items: [
            { label: 'How Manthana works', link: '/reference/architecture/' },
            { label: 'Privacy & security model', link: '/reference/privacy/' },
            { label: 'CLI reference', link: '/reference/cli/' },
            { label: 'Environment variables', link: '/reference/environment/' },
            { label: 'Troubleshooting', link: '/troubleshooting/' },
          ],
        },
      ],
    }),
  ],
});
