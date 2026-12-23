const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { Client } = require('@modelcontextprotocol/sdk/client/index.js');
const { StdioClientTransport } = require('@modelcontextprotocol/sdk/client/stdio.js');

test('listing preview survives MCP restarts, and wrong approval never opens a browser', async () => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'vinted-publishing-'));
  const photo = path.join(folder, 'phone.jpg');
  fs.writeFileSync(photo, Buffer.from([255,216,255,1,2,3]));
  const listing = { title:'iPhone 14 Plus', description:'Original description, with worn frame.', price:250,
    currency:'EUR', category:['Mobile phones'], condition:'Satisfactory', account:'Vinted #123',
    attributes:{}, parcel_size:'Small', request_id:'test-physical-device',
    photos:[{path:photo,sha256:createHash('sha256').update(fs.readFileSync(photo)).digest('hex')}] };
  async function connect() {
    const client = new Client({name:'listing-tools-test',version:'1.0'}, {capabilities:{}});
    const transport = new StdioClientTransport({ command:'node', args:['dist/bundle.js'], cwd:process.cwd(),
      env:{...process.env, MARKETPLACE_PUBLISH_DB:path.join(folder,'drafts.db'), VINTED_CDP_ENDPOINT:''} });
    await client.connect(transport);
    return client;
  }
  let client;
  try {
    client = await connect();
    const preview = await client.callTool({name:'prepare_listing',arguments:{listing}});
    assert.equal(preview.isError, undefined, JSON.stringify(preview));
    const first = JSON.parse(preview.content[0].text);
    assert.equal(first.listing.description, listing.description);
    assert.equal(first.listing.photos[0].sha256, listing.photos[0].sha256);
    await client.close();
    client = await connect();
    const second = JSON.parse((await client.callTool({name:'prepare_listing',arguments:{listing}})).content[0].text);
    assert.equal(second.draft_id, first.draft_id);
    const rejected = await client.callTool({name:'publish_listing',arguments:{draft_id:first.draft_id,approval_hash:'incorrect'}});
    assert.equal(rejected.isError, true);
    assert.match(rejected.content[0].text, /approval hash/);
  } finally {
    if(client) await client.close();
    fs.rmSync(folder,{recursive:true,force:true});
  }
});
