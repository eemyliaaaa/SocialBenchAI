"""Rendered navigation, fragment targets, assets and forms on both data states."""
from html.parser import HTMLParser
import unittest
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import app as api
from test_first_data_journey import JourneyFixture


class PageLinks(HTMLParser):
    def __init__(self,html):
        super().__init__()
        self.ids=set();self.links=[];self.assets=[];self.forms=[];self.duplicates=[]
        self.feed(html)

    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if attrs.get('id'):
            if attrs['id'] in self.ids:self.duplicates.append(attrs['id'])
            self.ids.add(attrs['id'])
        if tag=='a' and attrs.get('href'):self.links.append(attrs['href'])
        if tag in ('img','script') and attrs.get('src'):self.assets.append(attrs['src'])
        if tag=='link' and attrs.get('href') and attrs.get('rel') in ('stylesheet','icon'):self.assets.append(attrs['href'])
        if tag=='form':self.forms.append((attrs.get('action',''),attrs.get('method','get').upper()))


class NavigationAuditTests(JourneyFixture,unittest.TestCase):
    def audit(self,client,routes):
        cache={}
        def document(url):
            if url not in cache:
                response=client.get(url,follow_redirects=True)
                self.addCleanup(response.close)
                self.assertEqual(response.status_code,200,url)
                cache[url]=(response,PageLinks(response.get_data(as_text=True)) if response.mimetype=='text/html' else None)
            return cache[url]
        for route in routes:
            with self.subTest(route=route):
                _,page=document(route)
                self.assertIsNotNone(page)
                self.assertFalse(page.duplicates,(route,page.duplicates))
                for href in page.links:
                    target=urlsplit(urljoin(route,href))
                    if target.scheme or target.netloc:continue
                    destination=urlunsplit(('','',target.path,target.query,''))
                    _,linked=document(destination)
                    if target.fragment and linked is not None:
                        self.assertIn(unquote(target.fragment),linked.ids,(route,href))
                for asset in page.assets:
                    target=urlsplit(urljoin(route,asset))
                    if not target.scheme and not target.netloc:
                        with client.get(urlunsplit(('','',target.path,target.query,''))) as response:
                            self.assertEqual(response.status_code,200,(route,asset))
                adapter=api.app.url_map.bind('localhost')
                for action,method in page.forms:
                    if method=='DIALOG':continue
                    target=urlsplit(urljoin(route,action))
                    if target.scheme or target.netloc:continue
                    try:adapter.match(target.path,method=method)
                    except Exception as exc:self.fail(f'{route}: form {method} {action}: {exc}')

    @staticmethod
    def workspace_routes():
        return ['/dashboard','/data-collection','/data-review','/data-review?tab=sentiment','/competitor-benchmarking','/sentiment-analysis','/sentiment-analysis?kind=post','/strategy-lab','/reports','/getting-started','/profile']+[
            '/strategy-tools?tool='+tool for tool in ('blind-spots','mixed','radar','campaigns','content','experiments')]+[
            '/settings?section='+section for section,_,_ in api.ACCOUNT_SETTINGS_SECTIONS]

    def test_empty_workspace_navigation_assets_and_form_targets(self):
        self.audit(self.client,self.workspace_routes())

    def test_populated_workspace_navigation_assets_and_form_targets(self):
        self.save('post',text='Food and service update',likes='12',shares='3')
        self.save(text='Service lambat dan teruk',comment_id='main-1')
        self.save(business='Lepark Thai',text='Food sedap',comment_id='peer-1')
        self.client.get('/strategy-tools?tool=campaigns')
        self.client.get('/reports')
        with self.client.session_transaction() as state:
            tool_token=state['strategy_tools_csrf'];report_token=state['report_generation_token']
        self.client.post('/strategy-tools?tool=campaigns',data=dict(csrf_token=tool_token,action='campaign',title='Audit campaign',start=self.day,finish=self.day))
        self.client.post('/strategy-tools?tool=experiments',data=dict(csrf_token=tool_token,action='experiment',title='Audit experiment',theme='Service quality',action_text='Review service',start=self.day,finish=self.day,target='10'))
        report=self.client.post('/reports',data=dict(csrf_token=report_token,report_type='main',range='all'))
        self.assertEqual(report.status_code,303)
        self.audit(self.client,self.workspace_routes()+['/studies/campaign/1','/studies/experiment/1',report.headers['Location']])

    def test_public_navigation_assets_and_form_targets(self):
        self.audit(api.app.test_client(),['/','/login','/login?mode=signup','/forgot-password'])


if __name__=='__main__':unittest.main()
