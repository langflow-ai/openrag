const assert = require('node:assert/strict');
const {mkdtemp, readFile, rm, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const {test} = require('node:test');
const {createBlogFeedFiles} = require('@docusaurus/plugin-content-blog/lib/feed.js');
const {blogPostContainerID} = require('@docusaurus/utils-common');
const PrettyError = require('pretty-error');

test('Docusaurus rewrites links and images in blog feeds', async (t) => {
  const outDir = await mkdtemp(join(tmpdir(), 'openrag-feed-'));
  t.after(() => rm(outDir, {recursive: true, force: true}));
  await writeFile(
    join(outDir, 'post.html'),
    `<div id="${blogPostContainerID}"><a href="/docs">Read</a><img src="/logo.png"></div>`,
  );

  await createBlogFeedFiles({
    outDir,
    locale: 'en',
    siteConfig: {title: 'Docs', url: 'https://example.org', baseUrl: '/'},
    options: {routeBasePath: 'blog', feedOptions: {type: ['json'], limit: false}},
    blogPosts: [{
      metadata: {
        title: 'Post', permalink: '/post', date: new Date(),
        frontMatter: {}, authors: [], tags: [],
      },
    }],
  });

  const feed = JSON.parse(await readFile(join(outDir, 'blog', 'feed.json'), 'utf8'));
  const content = feed.items[0].content_html;
  assert.ok(content.includes('href="https://example.org/docs"'));
  assert.ok(content.includes('src="https://example.org/logo.png"'));
});

test('pretty-error renders build failures through RenderKid', () => {
  const output = new PrettyError().withoutColors().render(new Error('Build failed'));
  assert.match(output, /Build failed/);
});
