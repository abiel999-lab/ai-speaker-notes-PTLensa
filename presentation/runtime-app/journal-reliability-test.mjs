import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import Fastify from 'fastify';
import JSZip from 'jszip';
import { generationDirectory } from './server-dist/server/artifacts.js';
import { registerJournalRoutes } from './server-dist/server/journal-routes.js';
import { JOURNAL_BUILDING } from './server-dist/server/journal-state.js';
import { Repository } from './server-dist/server/repository.js';

function samplePdf() {
    const stream = 'BT /F1 16 Tf 60 710 Td (Source evidence for reliability testing.) Tj ET\n';
    const objects = [
        '<< /Type /Catalog /Pages 2 0 R >>',
        '<< /Type /Pages /Count 1 /Kids [3 0 R] >>',
        '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        '<< /Length '+stream.length+' >>\nstream\n'+stream+'endstream',
    ];
    const offsets = [0];
    let result='%PDF-1.4\n';
    for(const [index,object] of objects.entries()){
        offsets.push(result.length);
        result+=(index+1)+' 0 obj\n'+object+'\nendobj\n';
    }
    const xref=result.length;
    result+='xref\n0 6\n0000000000 65535 f \n'+offsets.slice(1).map(n=>String(n).padStart(10,'0')+' 00000 n \n').join('');
    result+='trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n'+xref+'\n%%EOF\n';
    return Buffer.from(result);
}
const root=await fs.mkdtemp(path.join(os.tmpdir(),'journal-reliability-'));
const repo=new Repository(root);
await repo.init();
const owner=randomUUID();
const app=Fastify();
const auth=async req=>{req.user={id:owner};};
registerJournalRoutes(app,{auth,enabled:true,failureRoot:root,repo,render:async()=>{throw new Error('simulated preview outage');}});
const pdf=samplePdf();
const payload={name:'fixture.pdf',sourcePagesOnly:true,exactSlideCount:2};
const project=()=>({id:randomUUID(),ownerId:owner,name:'Fixture',latestId:null,updatedAt:new Date().toISOString()});
async function checkDownload(projectId,jobId){
    let job;
    for(let i=0;i<120;i++){
        job=await repo.job(jobId,owner);
        if(job.status==='ready'||job.status==='failed')break;
        await new Promise(resolve=>setTimeout(resolve,250));
    }
    assert.equal(job.status,'ready',JSON.stringify(job));
    const response=await app.inject({method:'GET',url:'/api/journal/projects/'+projectId+'/result/'+jobId});
    assert.equal(response.statusCode,200);
    const data=response.rawPayload;
    const header=data.readUInt32BE(0);
    const meta=JSON.parse(data.subarray(4,4+header));
    assert.equal(meta.slides,2);
    assert.deepEqual(meta.sizes,[]);
    const zip=await JSZip.loadAsync(data.subarray(header+4,header+4+meta.pptxBytes));
    assert.ok(zip.file('ppt/slides/slide1.xml'));
    assert.ok(zip.file('ppt/slides/slide2.xml'));
    assert.equal(await fs.stat(path.join(generationDirectory(root,{...job,artifactId:undefined}),'journal-input.pdf')).then(()=>true,()=>false),false);
}
try {
    const first=project();
    await repo.saveProject(first);
    const pending={id:randomUUID(),projectId:first.id,ownerId:owner,status:JOURNAL_BUILDING,kind:'journal',
        createdAt:'2026-01-01T00:00:00Z',settings:{theme:'ivory'},journal:{name:payload.name},journalInputSaved:true};
    const folder=generationDirectory(root,pending);
    await fs.mkdir(folder,{recursive:true});
    await fs.writeFile(path.join(folder,'journal-input.pdf'),pdf);
    await fs.writeFile(path.join(folder,'journal-request.json'),JSON.stringify(payload));
    assert.ok(await repo.startJournalJob(first,pending));
    assert.ok(await repo.claimJob(pending.id,randomUUID(),-1,true));
    assert.equal(await repo.claimJob(pending.id,randomUUID()),null);
    await app.ready();
    await checkDownload(first.id,pending.id);

    const second=project();
    await repo.saveProject(second);
    const accepted=await app.inject({method:'POST',url:'/api/journal/projects/'+second.id+'/export',
        payload:{...payload,base64:pdf.toString('base64')}});
    assert.equal(accepted.statusCode,202,accepted.body);
    await checkDownload(second.id,accepted.json().id);
    console.log('Journal: reclaimed a crashed job, exported two slides, and downloaded during a preview outage.');
} finally {
    await app.close();
    await repo.close();
    await fs.rm(root,{recursive:true,force:true});
}
