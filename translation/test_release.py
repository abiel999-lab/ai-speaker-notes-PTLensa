import io,os,tempfile,unittest,json,zipfile
from pathlib import Path
from unittest.mock import patch
os.environ['TRANSLATION_STORAGE']=tempfile.mkdtemp()
import production_app as m
from fastapi.testclient import TestClient

class AccessTests(unittest.TestCase):
 def setUp(self):
  self.client=TestClient(m.app,base_url=m.ORIGIN)
  self.owner='00000000-0000-0000-0000-000000000001'
  self.plan='pro';self.credits=0
  self.billing=patch.object(m,'billing',side_effect=lambda *a,**kw:{'account':{'plan':self.plan,'credits':{'total':self.credits}}}).start()
 def tearDown(self):patch.stopall()
 def login(self,owner=None):
  token,who=m.SESSIONS.issue(owner or self.owner,subject=owner or self.owner,terms_version='translation-v1')
  self.client.cookies.set(m.COOKIE,token);return who
 def test_guest_cannot_upload_read_or_download(self):
  r=self.client.get('/',follow_redirects=False);self.assertEqual(r.status_code,303);self.assertTrue(r.headers['location'].startswith('https://notepreso.com/auth/translation/connect'))
  for method,url in [('get','/api/jobs'),('get','/api/jobs/'+self.owner+'/result'),('post','/api/jobs')]:self.assertEqual(getattr(self.client,method)(url).status_code,401)
 def test_previous_sign_out_still_checks_the_current_notes_account(self):
  self.client.cookies.set(m.SIGNED_OUT_COOKIE,'1')
  r=self.client.get('/',follow_redirects=False)
  self.assertEqual(r.status_code,303)
  self.assertTrue(r.headers['location'].startswith('https://notepreso.com/auth/translation/connect?state='))
 def test_free_has_no_workspace_upload_or_download(self):
  self.plan='free';who=self.login()
  r=self.client.get('/',follow_redirects=False);self.assertEqual(r.status_code,303);self.assertEqual(r.headers['location'],'https://notepreso.com/pricing')
  self.assertEqual(self.client.get('/api/jobs').status_code,403)
  self.assertEqual(self.client.post('/api/jobs',content=b'bad',headers={'Origin':m.ORIGIN,'X-CSRF-Token':who.csrf}).status_code,403)
  self.assertEqual(self.client.get('/api/jobs/'+self.owner+'/result').status_code,403)
 def test_pro_workspace_and_history(self):
  self.login();self.assertIn('id="form"',self.client.get('/').text)
  self.assertEqual(self.client.get('/api/jobs').json(),{'jobs':[]})
 def test_pro_revocation_is_immediate(self):
  self.login();self.assertEqual(self.client.get('/api/jobs').status_code,200)
  self.plan='free';self.assertEqual(self.client.get('/api/jobs').status_code,403)
 def test_billing_outage_fails_closed(self):
  self.login();self.billing.side_effect=m.BillingUnavailable()
  self.assertEqual(self.client.get('/api/jobs').status_code,503)
  self.assertEqual(self.client.get('/').status_code,503)
 def test_csrf_and_ownership(self):
  self.login();self.assertEqual(self.client.post('/api/jobs',headers={'Origin':m.ORIGIN}).status_code,403)
  self.assertEqual(self.client.get('/api/jobs/'+self.owner).status_code,404)
 def test_logout_rejects_previous_session_cookie(self):
  who=self.login()
  token=self.client.cookies.get(m.COOKIE)
  headers={'Origin':m.ORIGIN,'X-CSRF-Token':who.csrf}
  self.assertEqual(self.client.post('/api/auth/logout',headers=headers).status_code,200)
  replay=TestClient(m.app,base_url=m.ORIGIN,cookies={m.COOKIE:token})
  self.assertFalse(replay.get('/api/session').json()['authenticated'])
 def test_guide_sign_in_keeps_guide_destination(self):
  start=self.client.get('/auth/login?page=guide',follow_redirects=False)
  self.assertEqual(start.status_code,303)
  login=m.LOGIN.parse(start.cookies.get(m.LOGIN_COOKIE))
  self.assertEqual(login.terms_version,'translation-login-guide-v1')
 def test_language_catalog_and_guide(self):
  self.assertEqual(self.client.get('/how-to').status_code,200)
  self.login()
  langs=self.client.get('/api/languages').json()['languages']
  self.assertGreaterEqual(len(langs)-1,60);self.assertEqual(len(langs),len(set(langs)))
  self.assertIn('Chinese (Traditional)',langs)
  self.assertEqual(self.client.get('/how-to').status_code,200)
 def test_language_validation(self):
  who=self.login()
  r=self.client.post('/api/jobs',params={'filename':'test.pptx','job_id':self.owner,'target':'invalid'},headers={'Origin':m.ORIGIN,'X-CSRF-Token':who.csrf})
  self.assertEqual(r.status_code,400)

 def test_slide_credit_preflight_and_exact_balance_before_enqueue(self):
  from uuid import uuid4
  who=self.login();headers={'Origin':m.ORIGIN,'X-CSRF-Token':who.csrf}
  buffer=io.BytesIO()
  with zipfile.ZipFile(buffer,'w') as archive:
   archive.writestr('ppt/presentation.xml',f'<p:presentation xmlns:p="{m.P}"><p:sldIdLst><p:sldId id="256"/><p:sldId id="257"/></p:sldIdLst></p:presentation>')
  data=buffer.getvalue();self.credits=1;filename={'filename':'credit-check.pptx'}
  response=self.client.post('/api/jobs/preflight',params=filename,content=data,headers=headers)
  self.assertEqual(response.status_code,200)
  self.assertEqual(response.json(),{'slides':2,'required_credits':2,'available_credits':1})
  job=str(uuid4())
  with patch.object(m,'enqueue') as enqueue:
   response=self.client.post('/api/jobs',params={**filename,'job_id':job},content=data,headers=headers)
   self.assertEqual(response.status_code,402)
   self.assertEqual(response.json()['detail']['shortfall_credits'],1)
   self.assertEqual(self.client.get('/api/jobs/'+job).status_code,404)
   enqueue.assert_not_called()
   self.credits=2
   response=self.client.post('/api/jobs',params={**filename,'job_id':job},content=data,headers=headers)
   self.assertEqual(response.status_code,200)
   enqueue.assert_called_once_with(job)

 def test_sol_quote_reservation_and_saved_model(self):
  from uuid import uuid4
  who=self.login()
  headers={'Origin':m.ORIGIN,'X-CSRF-Token':who.csrf}
  buffer=io.BytesIO()
  with zipfile.ZipFile(buffer,'w') as archive:
   archive.writestr('ppt/presentation.xml',f'<p:presentation xmlns:p="{m.P}"><p:sldIdLst><p:sldId id="256"/><p:sldId id="257"/></p:sldIdLst></p:presentation>')
  data=buffer.getvalue()
  params={'filename':'sol.pptx','model':'gpt-6.2-sol'}
  self.credits=12
  quote=self.client.post('/api/jobs/preflight',params=params,content=data,headers=headers)
  self.assertEqual(quote.json(),{'slides':2,'required_credits':12,'available_credits':12})
  job=str(uuid4())
  with patch.object(m,'enqueue'):
   created=self.client.post('/api/jobs',params={**params,'job_id':job},content=data,headers=headers)
  self.assertEqual(created.status_code,200)
  self.assertEqual(m.read(m.job_path(job))['model'],'gpt-6.2-sol')
  receipts=[{'state':'reserved'},{'state':'committed','chargedCredits':12}]
  with patch.object(m,'billing',side_effect=receipts) as billing, patch.object(m,'translate_file'), patch.object(m,'OpenAITranslator') as translator:
   m.worker(job)
  self.assertEqual(billing.call_args_list[0].kwargs['maxCredits'],12)
  self.assertEqual(billing.call_args_list[0].kwargs['model'],'gpt-6.2-sol')
  self.assertEqual(translator.call_args.args[0],'gpt-6.2-sol')
  self.assertEqual(m.read(m.job_path(job))['charged_credits'],12)

 def test_sol_retry_quotes_same_price_and_preserves_operation_when_blocked(self):
  from uuid import uuid4
  who=self.login();headers={'Origin':m.ORIGIN,'X-CSRF-Token':who.csrf}
  job,operation=str(uuid4()),str(uuid4())
  folder=m.job_path(job);folder.mkdir()
  m.save(folder,{'id':job,'owner':self.owner,'model':'gpt-6.2-sol','slides':2,
                 'status':'failed','phase':'refunded','operation':operation})
  self.credits=11
  with patch.object(m,'enqueue') as enqueue:
   blocked=self.client.post('/api/jobs/'+job+'/retry',headers=headers)
   self.assertEqual(blocked.status_code,402)
   self.assertEqual(blocked.json()['detail']['required_credits'],12)
   self.assertEqual(m.read(folder)['operation'],operation)
   enqueue.assert_not_called()
   self.credits=12
   accepted=self.client.post('/api/jobs/'+job+'/retry',headers=headers)
   self.assertEqual(accepted.status_code,200)
   enqueue.assert_called_once_with(job)
  updated=m.read(folder)
  self.assertNotEqual(updated['operation'],operation)
  self.assertEqual(updated['phase'],'reserving')

if __name__=='__main__':unittest.main()
