import importlib.util
from pathlib import Path

def load():
    spec=importlib.util.spec_from_file_location('search_router_test',Path(__file__).parents[1]/'search_router.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

class Provider:
    def __init__(self,result):self.result=result;self.calls=[]
    def search(self,q,limit=5):self.calls.append((q,limit));return self.result

def test_healthy_searxng_never_uses_browser(monkeypatch):
    m=load();primary=Provider({'success':True,'data':{'web':[{'url':'https://example.org/','title':'Official'}]}})
    calls=[]
    monkeypatch.setattr(m,'get_provider',lambda name:(calls.append(name) or primary))
    result=m.SearchPipelineProvider().search('exact query',limit=3)
    assert result['success'] and result['data']['search_backend']=='searxng'
    assert calls==['searxng'] and primary.calls==[('exact query',3)]


def test_empty_or_failed_searxng_falls_back_once_without_changing_query(monkeypatch):
    for failed in [{'success':True,'data':{'web':[]}}, {'success':False,'error':'offline'}]:
        m=load();primary=Provider(failed);browser=Provider({'success':True,'data':{'web':[{'url':'https://example.org/','engine':'google'}]}});calls=[]
        monkeypatch.setattr(m,'get_provider',lambda name:(calls.append(name) or {'searxng':primary,'local-browser':browser}[name]))
        out=m.SearchPipelineProvider().search('site:example.org exact',limit=4)
        assert out['data']['search_backend']=='local-browser'
        assert out['data']['attempted_backends']==['searxng','local-browser']
        assert calls==['searxng','local-browser'] and browser.calls==[('site:example.org exact',4)]


def test_primary_exception_still_uses_only_local_free_fallback(monkeypatch):
    m=load();calls=[]
    class Failed:
        def search(self,*a,**k):raise TimeoutError('private diagnostic not for output')
    browser=Provider({'success':False,'error':'browser unavailable'})
    monkeypatch.setattr(m,'get_provider',lambda name:(calls.append(name) or {'searxng':Failed(),'local-browser':browser}[name]))
    result=m.SearchPipelineProvider().search('original')
    assert not result['success'] and calls==['searxng','local-browser']
    assert 'private diagnostic' not in str(result)
