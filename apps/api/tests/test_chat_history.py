import unittest,json
from uuid import uuid4
from unittest.mock import patch
from types import SimpleNamespace
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.core.models_db import Base,User,ChatMessage
from app.core.database import get_db
from app.core.security import create_access_token
from app.modules.auth.service import get_current_user
from app.modules.consultation.history_router import router
from app.modules.consultation.history_migration import ensure_chat_owner

class ChatTests(unittest.TestCase):
 def setUp(self):
  self.engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
  Base.metadata.create_all(self.engine);self.Session=sessionmaker(bind=self.engine)
  with self.Session() as db:
   db.add_all([User(user_id='alice',email='alice@test',password_hash='x',role='admin'),User(user_id='bob',email='bob@test',password_hash='x',role='student')]);db.commit()
  self.app=FastAPI();self.app.include_router(router,prefix='/api/v1');self.app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(user_id='alice')
  def database():
   with self.Session() as db:yield db
  self.app.dependency_overrides[get_db]=database
  self.patch=patch('app.modules.consultation.history_router.SessionLocal',self.Session);self.patch.start();self.client=TestClient(self.app)
 def tearDown(self):self.patch.stop();self.engine.dispose()
 def create(self):return self.client.post('/api/v1/chat/sessions').json()['session_id']
 def test_admin_without_student_profile_can_create_and_persist_greeting(self):
  sid=self.create();r=self.client.post(f'/api/v1/chat/sessions/{sid}/messages/stream',json={'prompt':'Xin chào'})
  self.assertEqual(r.status_code,200,r.text);self.assertIn('[DONE]',r.text)
  rows=self.client.get(f'/api/v1/chat/sessions/{sid}/messages').json();self.assertEqual([m['role'] for m in rows],['user','assistant']);self.assertIn('Chào bạn',rows[1]['content'])
  self.assertEqual(self.client.get('/api/v1/chat/sessions').json()[0]['title'],'Xin chào')
 def test_history_is_private(self):
  sid=self.create();self.app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(user_id='bob')
  self.assertEqual(self.client.get('/api/v1/chat/sessions').json(),[])
  for path in [f'/{sid}/messages']:
   self.assertEqual(self.client.get('/api/v1/chat/sessions'+path).status_code,404)
  self.assertEqual(self.client.post(f'/api/v1/chat/sessions/{sid}/messages/stream',json={'prompt':'Xin chào'}).status_code,404)
 def test_multi_turn_context_and_stream_saved(self):
  # Use a real authenticated ORM user so the test detects stale session access.
  del self.app.dependency_overrides[get_current_user]
  self.client.headers["Authorization"] = f"Bearer {create_access_token('alice')}"
  sid = self.create()
  path = f'/api/v1/chat/sessions/{sid}/messages'
  greeting = self.client.post(path + '/stream', json={'prompt': 'Xin chào'})
  self.assertEqual(greeting.status_code, 200, greeting.text)
  received = []
  long_prompt = 'So sánh ngành công nghệ thông tin. ' + 'Bối cảnh. ' * 700 + 'Nhớ đối chiếu thời gian tự học.'

  async def reply(**kwargs):
   received.append(kwargs)
   yield {'type': 'token', 'token': 'Kết quả '}
   yield {'type': 'token', 'token': '**có nguồn**'}
   yield {'type': 'done'}

  with patch('app.modules.consultation.history_router.career_advisory_service.run_advisory_flow', new=reply):
   for prompt in (long_prompt, 'Còn học phí thì sao?'):
    response = self.client.post(path + '/stream', json={'prompt': prompt})
    self.assertEqual(response.status_code, 200, response.text)
    self.assertIn('Kết quả **có nguồn**', response.text)
    self.assertEqual(response.text.count('"type": "token"'), 1)
    self.assertIn('"type": "composing"', response.text)
    self.assertIn('[DONE]', response.text)

  self.assertEqual(received[-1]['profile_data']['student_id'], 'alice')
  self.assertIn({'role': 'user', 'content': long_prompt}, received[-1]['history'])
  self.assertTrue(any(message['role'] == 'assistant' for message in received[-1]['history']))
  rows = self.client.get(path).json()
  self.assertEqual(len(rows), 6)
  self.assertEqual(rows[-1]['content'], 'Kết quả **có nguồn**')
 def test_interruption_preserves_the_question_without_publishing_a_draft(self):
  path = f'/api/v1/chat/sessions/{self.create()}/messages'
  prompt = 'Học phí ngành công nghệ thông tin là bao nhiêu?'
  partial = 'Phần tư vấn đang dở'

  async def reply(**kwargs):
   yield {'type': 'token', 'token': partial}
   yield {'type': 'interrupted', 'reason': 'length'}

  with patch('app.modules.consultation.history_router.career_advisory_service.run_advisory_flow', new=reply):
   response = self.client.post(path + '/stream', json={'prompt': prompt, 'target_year': 2027})
  self.assertEqual(response.status_code, 200)
  self.assertIn('"type": "composing"', response.text)
  self.assertIn('"reason": "length"', response.text)
  self.assertNotIn(partial, response.text)
  self.assertNotIn('[DONE]', response.text)
  rows = self.client.get(path).json()
  self.assertEqual([(message['role'], message['content']) for message in rows], [('user', prompt)])

 def test_missing_completion_does_not_publish_a_reply(self):
  path = f'/api/v1/chat/sessions/{self.create()}/messages'
  prompt = 'Cho tôi hỏi về học phí'

  async def reply(**kwargs):
   yield {'type': 'token', 'token': 'Một phần dữ liệu'}

  with patch('app.modules.consultation.history_router.career_advisory_service.run_advisory_flow', new=reply):
   response = self.client.post(path + '/stream', json={'prompt': prompt})
  self.assertIn('"reason": "connection"', response.text)
  self.assertNotIn('Một phần dữ liệu', response.text)
  self.assertNotIn('[DONE]', response.text)
  rows = self.client.get(path).json()
  self.assertEqual([(message['role'], message['content']) for message in rows], [('user', prompt)])

 def test_school_recommendation_uses_catalog_when_neo4j_cannot_resolve(self):
  prompt = 'tôi thi A00 27 điểm ở Hcm học trường nào'

  async def classify(*args):
   return 'RECOMMEND'

  async def extract(*args):
   return {'student_score': 27.0, 'student_group_code': 'A00', 'preferred_city': 'TP.HCM'}

  async def query(*args):
   raise ValueError('Cannot resolve address example.invalid:7687')

  with (
   patch('app.agent.graph.classify_intent', new=classify),
   patch('app.agent.graph.extract_slots_with_llm', new=extract),
   patch('app.agent.graph.execute_query_async', new=query),
  ):
   for year in (2026, 2027):
    with self.subTest(year=year):
     path = f'/api/v1/chat/sessions/{self.create()}/messages'
     response = self.client.post(path + '/stream', json={'prompt': prompt, 'target_year': year})
     self.assertEqual(response.status_code, 200)
     self.assertIn('[DONE]', response.text)
     self.assertNotIn('"type": "interrupted"', response.text)
     saved = self.client.get(path).json()[-1]
     self.assertEqual(saved['role'], 'assistant')
     self.assertEqual(saved['evidence'], [])
     self.assertIn('tổ hợp A00' if year == 2026 else 'Tổ hợp **A00**', saved['content'])
     if year == 2026:
      self.assertIn('Điểm THPT 2026 để đối chiếu', saved['content'])
      self.assertIn('Đại học', saved['content'])
     else:
      self.assertIn('chưa thể xác nhận điểm của năm đó', saved['content'])
      self.assertNotIn('Điểm THPT 2026 để đối chiếu', saved['content'])

 def test_saved_question_can_be_retried_and_completed_reply_is_replayed(self):
  path = f'/api/v1/chat/sessions/{self.create()}/messages'
  prompt = 'Phân tích ngành Tài chính - Ngân hàng tại ULAW'
  calls = []

  async def generate(**kwargs):
   calls.append(kwargs)
   if len(calls) == 1:
    yield {'type': 'token', 'token': 'Nội dung chưa hoàn tất'}
    yield {'type': 'interrupted', 'reason': 'timeout'}
   else:
    yield {'type': 'token', 'token': 'Câu trả lời hoàn chỉnh'}
    yield {'type': 'done'}

  with patch('app.modules.consultation.history_router.career_advisory_service.run_advisory_flow', new=generate):
   first = self.client.post(path + '/stream', json={'prompt': prompt})
   self.assertIn('"reason": "timeout"', first.text)
   self.assertNotIn('Nội dung chưa hoàn tất', first.text)
   message_id = self.client.get(path).json()[0]['message_id']
   body = {'prompt': prompt, 'message_id': message_id}
   retried = self.client.post(path + '/stream', json=body)
   replayed = self.client.post(path + '/stream', json=body)

  self.assertEqual(len(calls), 2)
  self.assertFalse(calls[0]['prefer_native'])
  self.assertTrue(calls[-1]['prefer_native'])
  self.assertEqual(calls[-1]['history'], [{'role': 'user', 'content': prompt}])
  for response in (retried, replayed):
   self.assertEqual(response.status_code, 200)
   self.assertIn('[DONE]', response.text)
   self.assertIn('Câu trả lời hoàn chỉnh', response.text)
  rows = self.client.get(path).json()
  self.assertEqual([(row['role'], row['content']) for row in rows],
                   [('user', prompt), ('assistant', 'Câu trả lời hoàn chỉnh')])

 def test_message_id_replay_cannot_change_a_question_or_move_it_between_sessions(self):
  path = f'/api/v1/chat/sessions/{self.create()}/messages/stream'
  body = {'prompt': 'Xin chào', 'message_id': str(uuid4())}
  self.assertIn('[DONE]', self.client.post(path, json=body).text)
  self.assertEqual(self.client.post(path, json={**body, 'prompt': 'Hello'}).status_code, 409)
  other_path = f'/api/v1/chat/sessions/{self.create()}/messages/stream'
  self.assertEqual(self.client.post(other_path, json=body).status_code, 409)
  self.assertIn('[DONE]', self.client.post(path, json={'prompt': 'Hello'}).text)
  self.assertEqual(self.client.post(path, json=body).status_code, 409)

 def test_interrupted_portfolio_returns_verified_programs_as_one_saved_answer(self):
  path = f'/api/v1/chat/sessions/{self.create()}/messages'
  program = {
   'program_name': 'Ngành có dữ liệu',
   'university_name': 'Trường có dữ liệu',
   'admission_score': 26.5,
   'score_margin': 0.5,
  }
  portfolio = {'type': 'portfolio', 'data': {'reach': [], 'target': [program], 'safe': []}}

  async def flow(**kwargs):
   yield {'type': 'intent', 'data': {'student_score': 27, 'subject_group': 'A00'}}
   yield portfolio
   yield {'type': 'token', 'token': 'Nội dung dở dang'}
   yield {'type': 'interrupted', 'reason': 'busy'}

  with patch('app.modules.consultation.history_router.career_advisory_service.run_advisory_flow', new=flow):
   response = self.client.post(path + '/stream', json={'prompt': '27 điểm A00 nên học ngành nào?'})
  self.assertIn('[DONE]', response.text)
  self.assertEqual(response.text.count('"type": "token"'), 1)
  self.assertNotIn('Nội dung dở dang', response.text)
  messages = self.client.get(path).json()
  self.assertEqual([message['role'] for message in messages], ['user', 'assistant'])
  self.assertIn('Ngành có dữ liệu', messages[-1]['content'])
  self.assertIn('27 điểm tổ hợp A00', messages[-1]['content'])
  self.assertEqual(messages[-1]['evidence'], [portfolio])

 def test_followup_overrides_city_and_keeps_prior_score(self):
  from app.modules.graphrag.profile_context import build_profile_intent
  p=SimpleNamespace(academic={'subject_scores':{}},background={},health={},gender='Other',latest_riasec={'result_code':'RIA'},latest_mbti=None)
  intent=build_profile_intent(p,'Chuyển sang Hà Nội nhé',2026,['Em thi A00 được 26 điểm ở TP.HCM, ngân sách 30 triệu'])
  self.assertEqual(intent.student_score,26)
  self.assertEqual(intent.preferred_city,'Hà Nội')
  self.assertEqual(intent.max_annual_budget,30000000)
 def test_migration_can_run_twice(self):ensure_chat_owner(self.engine);ensure_chat_owner(self.engine)
 def test_migration_upgrades_legacy_table_and_backfills(self):
  from sqlalchemy import text
  legacy=create_engine('sqlite://')
  with legacy.begin() as db:
   db.execute(text('CREATE TABLE users (user_id VARCHAR(36) PRIMARY KEY)'))
   db.execute(text("INSERT INTO users VALUES ('old-user')"))
   db.execute(text('CREATE TABLE chat_sessions (session_id VARCHAR(36) PRIMARY KEY,student_id VARCHAR(36))'))
   db.execute(text("INSERT INTO chat_sessions VALUES ('old-thread','old-user')"))
  ensure_chat_owner(legacy);ensure_chat_owner(legacy)
  with legacy.connect() as db:self.assertEqual(db.execute(text('SELECT owner_user_id FROM chat_sessions')).scalar(),'old-user')
  legacy.dispose()
if __name__=='__main__':unittest.main()
