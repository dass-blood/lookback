import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

const repo = 'lookback';
const site = 'https://dass-blood.github.io';
const base = '/' + repo + '/';
const group = (label, ...slugs) => ({ label, items: slugs.map((slug) => ({ slug })) });

export default defineConfig({
  site,
  base,
  publicDir: '../assets',
  trailingSlash: 'always',
  integrations: [
    starlight({
      title: repo,
      favicon: '/icon.png',
      credits: false,
      expressiveCode: { minSyntaxHighlightingColorContrast: 6.3, defaultProps: { wrap: true } },
      head: [
        {
          tag: 'meta',
          attrs: { property: 'og:image', content: site + base + 'social-preview.png' },
        },
        {
          tag: 'meta',
          attrs: {
            property: 'og:image:alt',
            content: 'Lookback compares compiler bugs across Blood releases',
          },
        },
        { tag: 'meta', attrs: { name: 'twitter:card', content: 'summary_large_image' } },
        { tag: 'meta', attrs: { name: 'twitter:image', content: site + base + 'banner.png' } },
      ],
      components: {
        SiteTitle: './src/components/Brand.astro',
        Hero: './src/components/Hero.astro',
        Footer: './src/components/Footer.astro',
      },
      customCss: ['./src/styles/manual.css'],
      social: [{ icon: 'github', label: 'GitHub', href: 'https://github.com/dass-blood/' + repo }],
      sidebar: [
        group('Get started', 'overview', 'installation', 'quickstart'),
        group('Concepts', 'concepts/matrix', 'concepts/schema'),
        group(
          'Guides',
          'guides/ci',
          'guides/upgrade',
          'guides/add-advisory',
          'guides/troubleshooting',
        ),
        group('Reference', 'reference/cli', 'reference/catalog', 'reference/action'),
        group(
          'Compatibility',
          'compatibility/platforms',
          'compatibility/releases',
          'compatibility/limitations',
        ),
        group(
          'Development',
          'development/architecture',
          'development/tests',
          'development/contributing',
          'development/security',
        ),
      ],
    }),
  ],
});
