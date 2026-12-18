"""Loopback desktop smoke fixture. Use from backend via python -m tests.desktop_fixture --desktop."""
import tempfile
from pathlib import Path
from unittest.mock import patch
import httpx

from app.ai.classification import Classification
from app.auth import credentials
from app.database import session
import desktop

repo=dict(id=42,full_name='fixture/orbit',name='orbit',private=False,archived=False,has_issues=True,html_url='https://github.com/fixture/orbit')
stamp='2026-12-16T13:00:00Z'
label=dict(id=5,name='bug',color='ff0000')
issues=[dict(id=200+i,number=i,title=title,body=None,comments=0,user={'login':'octocat'},
            labels=[label] if i==1 else [],state='closed' if i==3 else 'open',created_at=stamp,updated_at=stamp,
            html_url=repo['html_url']+'/issues/'+str(i))
        for i,title in enumerate(['Login crash on Windows','Login crash on startup','Document CLI flags','Sign-in page freezes'],1)]
profile=dict(id=1,login='fixture',avatar_url='',html_url='https://github.com/fixture')
store={}


async def request(self,method,url,**kwargs):
    path=httpx.URL(url).path
    values={
        '/login/device/code':dict(device_code='private',user_code='TEST-1234',verification_uri='https://github.com/login/device',interval=2),
        '/login/oauth/access_token':dict(access_token='fixture'),
        '/user':profile,
        '/user/installations':dict(installations=[dict(id=1,account={'login':'fixture','type':'User'},
            repository_selection='all',permissions={'issues':'write'})]),
        '/user/installations/1/repositories':dict(repositories=[repo]),
        '/repos/fixture/orbit/issues':issues,'/repos/fixture/orbit/labels':[label],
    }
    if path in values:
        return httpx.Response(200,json=values[path],request=httpx.Request(method,url))
    if path.startswith('/repos/fixture/orbit/issues/'):
        item=issues[int(path.split('/')[-1])-1]
        if method=='PATCH':
            item.update(kwargs['json'])
        return httpx.Response(200,json=item,request=httpx.Request(method,url))
    raise AssertionError(path)


if __name__=='__main__':
    result=Classification(category='bug',priority='critical',severity='major',labels=['bug'],confidence=0.9,reason='Login crash.')
    with (tempfile.TemporaryDirectory() as tmp,
          patch.object(session,'default_path',return_value=Path(tmp)/'fixture.db'),
          patch.object(credentials,'backend') as vault,
          patch.object(httpx.AsyncClient,'request',request),
          patch('app.ai.ollama_provider.models',return_value=['demo']),
          patch('app.embeddings.ollama.candidates',return_value=[]),
          patch('app.ai.ollama_provider.classify',return_value=result)):
        vault.return_value.get_password.side_effect=lambda s,u:store.get((s,u))
        vault.return_value.set_password.side_effect=lambda s,u,v:store.update({(s,u):v})
        vault.return_value.delete_password.side_effect=lambda s,u:store.pop((s,u))
        desktop.main()
