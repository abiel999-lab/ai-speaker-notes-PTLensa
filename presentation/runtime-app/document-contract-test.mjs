import assert from 'node:assert/strict';import fs from 'node:fs/promises';import os from 'node:os';import path from 'node:path';import {randomUUID} from 'node:crypto';
import {createApp} from './server-dist/server/app.js';import {documentPlanFormatFor} from './server-dist/server/document-plan.js';
let failure='';globalThis.fetch=async(url,init)=>{assert.equal(String(url),'https://api.openai.com/v1/responses');const body=JSON.parse(init.body),context=JSON.parse(body.input),p=body.text.format.schema.properties.slides.items.properties;
 assert.equal(p.title.maxLength,100);assert.equal(p.points.maxItems,3);assert.equal(p.points.items.maxLength,220);assert.deepEqual(p.sourceIds.items.enum,context.documents.map(d=>d.sourceId));assert.equal(p.visualIds.maxItems,0);if(!failure)assert.ok(context.documents[0].text.length>60000);
 if(failure==='http')return Response.json({error:'provider unavailable'},{status:503});
 const ids=context.documents.map(d=>d.sourceId),slide=(kind,title)=>({kind,title,points:['Source-grounded scientific explanation.'],visualIds:[],sourceIds:ids});
 const result={slides:[slide('cover','Research presentation'),slide('content','Methods'),slide('content','Results'),slide('references','References')]};if(failure==='schema')result.slides[1].title='x'.repeat(101);
 return Response.json({status:'completed',output:[{content:failure==='empty'?[]:[{type:'output_text',text:failure==='json'?'invalid-json':JSON.stringify(result)}]}]});};
const root=await fs.mkdtemp(path.join(os.tmpdir(),'document-contract-'));const {app}=await createApp({root,production:false,origin:'http://localhost:14310',host:'127.0.0.1',port:14310,render:false,key:'fixture-only',model:'gpt-6-luna',localAdmin:false});
try{
 const workspace={kind:'document',brief:'Explain this research',policy:'draft',resources:[{id:randomUUID(),name:'Research.txt',role:'content',text:'Research evidence. '.repeat(5000)}]};
 const headers={host:'localhost:14310'};
 async function request(input=workspace){return app.inject({method:'POST',url:'/api/workspace/draft',headers,payload:{workspace:input,model:'gpt-6.1-terra',language:'English',reasoningEffort:'high',sections:3}});}
 let response=await request();assert.equal(response.statusCode,200);assert.equal(response.json().slideCount,4);
 const text='# Reliability evidence\n\nThe fixture preserves this evidence during a provider outage.';
 const smaller={...workspace,resources:[{...workspace.resources[0],text}]};
 for(const type of ['schema','json','empty','http']){
    failure=type;response=await request(smaller);
    assert.equal(response.statusCode,200,response.body.slice(0,300));
    assert.equal(response.json().recovery,true);
    assert.equal(response.json().source.trim(),text);
 }
 const source=response.json().source;
 const saved=await app.inject({method:'POST',url:'/api/projects',headers,payload:{name:'Recovery test',source,workspace:smaller,mode:'markdown'}});
 assert.equal(saved.statusCode,200,saved.body.slice(0,300));
 const {project}=saved.json();
 const settings={theme:'ivory',mode:'markdown',images:false,useAI:true,documentMode:true,creationMode:'creative',creativePrompt:smaller.brief,model:'gpt-6.1-terra',reasoningEffort:'high',presentationLanguage:'English',coverAssetId:null};
 const submitted=await app.inject({method:'POST',url:'/api/projects/'+project.id+'/generate',headers,payload:{settings}});
 assert.equal(submitted.statusCode,202,submitted.body.slice(0,300));
 const idOfJob=submitted.json().generation.id;
 let download;
 for(let attempt=0;attempt<120;attempt++){
    download=await app.inject({method:'GET',url:'/api/generations/'+idOfJob+'/export',headers});
    if(download.statusCode===200)break;
    await new Promise(resolve=>setTimeout(resolve,250));
 }
 assert.equal(download.statusCode,200,download.body.slice(0,200));
 assert.equal(download.rawPayload.subarray(0,2).toString(),'PK');
 const id=randomUUID(),sourceId=workspace.resources[0].id;const visualFormat=documentPlanFormatFor({visuals:[{assetId:id}],documents:[{sourceId}]});assert.deepEqual(visualFormat.schema.properties.slides.items.properties.visualIds.items.enum,[id]);
 console.log(JSON.stringify({status:'passed',longDocument:true,providerAndValidatorConstraintsAligned:true,knownIdsOnly:true,schemaJsonEmptyAndProviderOutageRecover:true,fallbackPptxDownload:true,paidApiCalls:0}));
}finally{await app.close();}
