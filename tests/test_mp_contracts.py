"""Real upstream code/HTTP-library contracts without importing a running MP app."""
import ast
from contextlib import contextmanager
from copy import deepcopy
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace
import importlib.util
import sys
import unittest
from unittest.mock import patch

from test_family import Base, ROOT, PKG, Response, torrent
from homebrush.policy import defaults, GuardError
from homebrush.qb import QbPort


def module(name, **attrs):
    m=ModuleType(name)
    m.__dict__.update(attrs)
    return m


def load_class(file, name, env):
    tree=ast.parse(file.read_text('utf-8'))
    cls=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name==name)
    code=ast.Module(body=[ast.ImportFrom(module='__future__',names=[ast.alias(name='annotations')],level=0),cls],type_ignores=[])
    exec(compile(ast.fix_missing_locations(code),str(file),'exec'),env)
    return env[name]


class ContractTests(Base):
    def test_mp_service_remains_active_when_admission_off_but_records_exist(self):
        self.add()
        p=self.load_plugin();p.init_plugin({**defaults(),'downloader':'existing-qb'})
        p._journal.data=deepcopy(self.j.data);p._journal.save()
        p.init_plugin({**defaults(),'downloader':'existing-qb','enabled':False})
        self.assertTrue(p.get_state())
        self.assertFalse(p._config['enabled'])
        self.assertEqual({x['id'] for x in p.get_service()}, {'HomeBrushTick', 'HomeBrushTraffic'})
    def stub_app(self):
        class PluginBase:
            def get_data_path(inner):return Path(self.temp.name)/'plugin'
        class DownloaderHelper:
            def get_configs(inner):return {'existing-qb':object()}
        class SitesHelper:
            def get_indexers(inner):return [{'id':1,'name':'天空','domain':'https://hdsky.me/'}]
            def get_indexer(inner,domain):return {'id':'hdsky','name':'天空','domain':'https://hdsky.my/','api_url':'https://api.example.invalid/api/v1'}
        class SiteOper:
            def list(inner):return [SimpleNamespace(id=1,name='天空',domain='hdsky.me',url='https://hdsky.me/',is_active=False,cookie='TEST-ONLY')]
            def get(inner,site_id):return next((x for x in inner.list() if x.id==site_id),None)
        mods={name:module(name) for name in ['app','app.sdk','app.db','app.db.oper','app.modules','app.modules.indexer','app.modules.indexer.spider']}
        mods.update({
            'app.sdk.plugin':module('app.sdk.plugin',_PluginBase=PluginBase),
            'app.sdk.services':module('app.sdk.services',DownloaderHelper=DownloaderHelper),
            'app.sdk.network':module('app.sdk.network',SitesHelper=SitesHelper),
            'app.sdk.logging':module('app.sdk.logging',logger=SimpleNamespace(warning=lambda *a:None)),
            'app.db.oper.site':module('app.db.oper.site',SiteOper=SiteOper),
        })
        patch.dict(sys.modules,mods).start()
        return mods

    def load_plugin(self):
        self.stub_app()
        spec=importlib.util.spec_from_file_location('contract_homebrush',PKG/'__init__.py',submodule_search_locations=[str(PKG)])
        m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
        return m.HomeBrush()

    def test_disabled_sites_visible_when_downloader_catalog_unavailable(self):
        p=self.load_plugin();p.init_plugin(defaults())
        def fail(_):raise RuntimeError('service catalog unavailable')
        with patch.object(sys.modules['app.sdk.services'].DownloaderHelper,'get_configs',fail):
            forms,_=p.get_form()
        fields={}
        def walk(n):
            if isinstance(n,list):
                for v in n:walk(v)
            elif isinstance(n,dict):
                props=n.get('props',{})
                if 'model' in props:fields[props['model']]=props
                walk(n.get('content',[]))
        walk(forms)
        self.assertEqual(fields['downloader']['items'],[])
        self.assertEqual(fields['hdsky_site_id']['items'],[{'title':'天空','value':1}])
        self.assertFalse(p.get_state())

    def test_site_lookup_binds_saved_id_url_and_native_api_route(self):
        p=self.load_plugin();p.init_plugin(defaults())
        row=p._lookup(1)
        self.assertEqual(row['id'],1)
        self.assertEqual(row['domain'],'https://hdsky.me/')
        self.assertEqual(row['api_url'],'https://api.example.invalid/api/v1')
        self.assertFalse(row['is_active'])
        self.assertIsNone(p._lookup(2))

    def test_real_plugin_form_all_station_numeric_fields_and_budget_save(self):
        p=self.load_plugin();p.init_plugin(defaults());forms,config=p.get_form()
        fields={}
        def walk(n):
            if isinstance(n,list):
                for x in n:walk(x)
            if isinstance(n,dict):
                props=n.get('props',{})
                if 'model' in props:fields[props['model']]=(n['component'],props)
                walk(n.get('content',[]))
        walk(forms)
        self.assertEqual(fields['budget_gb'][0],'VTextField')
        self.assertEqual(fields['budget_gb'][1]['type'],'number')
        for key in ['hdsky','hhclub','hdhome','audiences','hddolby']:
            for name in ['interval','poll_minutes','max_downloads','min_gb','max_gb','before_minutes']:
                self.assertEqual(fields[key+'_'+name][1]['type'],'number')
        p.init_plugin({**config,'budget_gb':'300'})
        self.assertEqual(p._config['budget_gb'],300)
        self.assertEqual(p.get_service(),[])
        self.assertEqual(p.get_api(),[])

    def test_invalid_new_config_keeps_old_deadline_downloader(self):
        p=self.load_plugin();p.init_plugin({**defaults(),'downloader':'original'})
        p._journal.data['last_config']={**defaults(),'downloader':'original'};p._journal.save()
        p.init_plugin({'budget_gb':-1})
        self.assertEqual(p._config['downloader'],'original')
        self.assertFalse(p._config['enabled'])
        self.assertTrue(p._config_error)

    def test_existing_qb_native_parameter_names(self):
        tree=ast.parse((ROOT/'upstream'/'qbittorrentapi-torrents.py').read_text('utf-8'))
        fn=next(x for x in ast.walk(tree) if isinstance(x,ast.FunctionDef) and x.name=='torrents_add')
        args={x.arg for x in fn.args.args+fn.args.kwonlyargs}
        sent=[]
        class Client:
            def torrents_add(inner,**kw):sent.append(kw);return 'Ok.'
        QbPort(Client()).add_stopped(torrent(),dict(save_path='/downloads/x/complete/a',download_path='/downloads/x/incomplete/a',category='天空',owner_tag='own'))
        self.assertTrue(set(sent[0])<=args)
        self.assertIs(sent[0]['use_auto_torrent_management'],False)
        self.assertIs(sent[0]['is_paused'],True)
        self.assertIs(sent[0]['is_stopped'],True)
        self.assertEqual(sent[0]['tags'],['vertex'])
        self.assertNotIn('urls',sent[0])
        self.assertNotIn('cookie',sent[0])

    def test_native_dolby_spider_recipe_and_strict_raw_hr(self):
        self.stub_app()
        class MediaType(Enum):
            MOVIE='电影';TV='电视剧';MUSIC='音乐';UNKNOWN='未知'
        native=load_class(ROOT/'upstream'/'hddolby.py','HddolbySpider',dict(
            MediaType=MediaType,urlparse=__import__('urllib.parse',fromlist=['urlparse']).urlparse,
            get_configured_system_config=lambda:None,get_runtime_setting=lambda x:None,
            site_rules=SimpleNamespace(extract_domain=lambda url:'hddolby.com'),
            logger=SimpleNamespace(warn=lambda *a:None,warning=lambda *a:None)))
        module_name='app.modules.indexer.spider.hddolby'
        patch.dict(sys.modules,{module_name:module(module_name,HddolbySpider=native)}).start()
        spec=importlib.util.spec_from_file_location('homebrush.dolby',PKG/'dolby.py')
        m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
        s=m.GuardedHddolbySpider({'domain':'https://www.uhddolby.com/','apikey':'TEST-ONLY',
                                  'api_url':'https://api.hddolby.com/api/v1'})
        calls=[]
        row=dict(id=1,name='fixture',size=3_000_000_000,promotion_time_type=2,
            promotion_until='2026-10-27 10:00:00',added='2026-10-26 10:00:00',hr=1,downhash='FAKE-DOWNHASH')
        s.family_request=lambda *args:(calls.append(args) or Response(body={'data':[row]}))
        failed,parsed=s.search('')
        self.assertFalse(failed)
        self.assertEqual(calls[0][0],'https://www.uhddolby.com/api/v1/torrent/search')
        self.assertEqual(calls[0][1]['x-api-key'],'TEST-ONLY')
        self.assertNotIn('User-Agent',calls[0][1]);self.assertNotIn('Cookie',calls[0][1])
        self.assertEqual(s.family_raw_results[0]['hr'],1)
        self.assertEqual(calls[0][2]['page_size'],100)
        # Native default parser does not supply HR; family layer retains raw HR.
        from homebrush.parsers import dolby_candidates
        self.assertTrue(dolby_candidates(s.family_raw_results,'https://www.uhddolby.com/')[0].hr)

    def test_actual_mp_http_and_requests_no_ua_cookie_redirect_or_retry(self):
        import requests
        from requests import Response as RequestsResponse, Session
        from urllib3.util import SKIP_HEADER
        from urllib3.connection import HTTPConnection
        self.stub_app()
        native=load_class(ROOT/'upstream'/'mp-http.py','RequestUtils',dict(
            requests=requests,Session=Session,contextmanager=contextmanager,
            _default_user_agent=None,with_correlation_header=lambda h:{**h,'X-Correlation-ID':'test'},
            _REQUESTS_RETRY_IDEMPOTENT_METHODS={'GET','HEAD','OPTIONS'}))
        sys.modules['app.sdk.network'].RequestUtils=native
        from homebrush.transport import MpSender
        captured=[]
        def send(adapter,request,**kwargs):
            captured.append((request,kwargs))
            r=RequestsResponse();r.status_code=200;r._content=b'de';r.url=request.url
            return r
        with patch('requests.adapters.HTTPAdapter.send',send):
            MpSender()('GET','https://www.uhddolby.com/download.php?id=1&downhash=TEST',{},None)
        req,kwargs=captured[0]
        self.assertEqual(req.headers['User-Agent'],SKIP_HEADER)
        self.assertNotIn('Cookie',req.headers);self.assertNotIn('X-Correlation-ID',req.headers)
        self.assertTrue(kwargs['verify'])
        # Exercise urllib3's actual wire header writer without any socket.
        wire=[];conn=HTTPConnection('example.invalid');conn.send=lambda data:wire.append(data)
        conn.request('GET','/',headers=dict(req.headers))
        self.assertNotIn(b'user-agent:',b''.join(wire).lower())
        self.assertNotIn(b'cookie:',b''.join(wire).lower())
        attempts=[]
        def failed(*a,**kw):attempts.append(1);raise requests.ConnectionError('private url not for logs')
        with patch('requests.adapters.HTTPAdapter.send',failed),self.assertRaises(GuardError):
            MpSender()('GET','https://www.uhddolby.com/download.php?id=1&downhash=TEST',{},None)
        self.assertEqual(len(attempts),1)


if __name__=='__main__':unittest.main(verbosity=2)
