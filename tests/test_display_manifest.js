"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm"),crypto=require("node:crypto"),zlib=require("node:zlib");
const test=require("node:test");

for (const name of ["future-candidates.json", "future-tracking.json"]) test(`display reader verifies ${name} bytes and rejects a stale generation`,async()=>{
  const source=fs.readFileSync("docs/app.js","utf8"),start=source.indexOf("  async function readDisplayJSON("),end=source.indexOf("\n  async function ",start+10);
  const payload=JSON.stringify({results:{preserved:{}},summary:{review_queue:{completed_documents:184,failed_versions:3696}}});
  const envelope={format:"bct-sidecar-display-v1",source_document_sha256:"current",payload,payload_sha256:crypto.createHash("sha256").update(payload).digest("hex")};
  let expected="current",corrupt=false;
  const context={TextEncoder,crypto:crypto.webcrypto,Response,DecompressionStream,fetch:async url=>url.includes(".ui.json.gz")
    ?new Response(zlib.gzipSync(JSON.stringify({...envelope,payload_sha256:corrupt?"bad":envelope.payload_sha256})))
    :new Response(JSON.stringify({document_sha256:expected}))};
  vm.createContext(context);vm.runInContext(source.slice(start,end)+"\nglobalThis.readDisplay=readDisplayJSON;",context);
  const doc=await context.readDisplay("https://example.test/",name,{});
  assert.equal(doc.summary.review_queue.completed_documents,184);assert.equal(doc.summary.review_queue.failed_versions,3696);
  expected="later";await assert.rejects(context.readDisplay("https://example.test/",name,{}),/generation is stale/);
  expected="current";corrupt=true;await assert.rejects(context.readDisplay("https://example.test/",name,{}),/hash mismatch/);
});

test("sharded display reconstructs exact archive and rejects corrupt part",async()=>{
  const source=fs.readFileSync("docs/app.js","utf8"),start=source.indexOf("  async function readDisplayJSON("),end=source.indexOf("\n  async function ",start+10);
  const payload=JSON.stringify({results:{a:{title:"preserved"}},hypotheses:{}});
  const sha=x=>crypto.createHash("sha256").update(x).digest("hex");
  const archive=zlib.gzipSync(JSON.stringify({format:"bct-sidecar-display-v1",source_document_sha256:"current",payload,payload_sha256:sha(payload)}));
  const parts=[archive.subarray(0,80),archive.subarray(80)];
  const entries=parts.map(p=>({path:"future-candidates.ui.shards/by-sha256/"+sha(p)+".part",sha256:sha(p),size:p.length}));
  const manifest={format:"bct-sidecar-display-shards-v1",source_document_sha256:"current",archive_sha256:sha(archive),archive_size:archive.length,parts:entries};
  let corrupt=false;
  const context={TextEncoder,Uint8Array,crypto:crypto.webcrypto,Response,DecompressionStream,fetch:async url=>{
    if(url.includes(".ui.json.gz"))return new Response(zlib.gzipSync(JSON.stringify(manifest)));
    const i=entries.findIndex(p=>url.includes(p.path));
    if(i>=0)return new Response(corrupt&&i===1?Buffer.alloc(parts[i].length):parts[i]);
    return new Response(JSON.stringify({document_sha256:"current"}));
  }};
  vm.createContext(context);vm.runInContext(source.slice(start,end)+"\nglobalThis.readDisplay=readDisplayJSON;",context);
  const result=await context.readDisplay("https://example.test/","future-candidates.json",{});
  assert.equal(result.results.a.title,"preserved");
  corrupt=true;await assert.rejects(context.readDisplay("https://example.test/","future-candidates.json",{}),/hash mismatch/);
});
