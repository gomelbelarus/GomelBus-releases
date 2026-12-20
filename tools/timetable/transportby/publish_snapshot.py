"""Atomically publish exactly two prepared feed paths, using an ephemeral workflow token.

No APK, Android source, keys, raw API responses, local route aliases, or personal
credentials are published. A non-fast-forward ref update preserves the prior feed.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from collect_snapshot import read_previous
from build_snapshot import json_bytes

REPOSITORY='gomelbelarus/GomelBus-releases'
ALLOWED={'timetable/transportby-v1.json.gz','timetable/status.json'}


def require(condition,message='prepared feed validation failed'):
    if not condition:raise ValueError(message)


def validate(snapshot,status):
    require(snapshot['schemaVersion']==1 and snapshot['provider']=='transportby')
    copy=dict(snapshot);identity=copy.pop('snapshotId')
    require(hashlib.sha256(json_bytes(copy)).hexdigest()==identity,'snapshot content identity mismatch')
    require(status['snapshotId']==identity and status['provider']=='transportby')
    coverage=snapshot['coverage'];require(coverage['allExpectedRecordsAccountedFor']is True)
    require(coverage['routeCount']==len(snapshot['routes']) and coverage['platformCount']==len(snapshot['geoStops']))
    require(coverage['sourceRoutePlatformPairs']*100>=coverage['expectedRoutePlatformPairs']*95)
    counts=coverage['dayStates'];require(counts['unavailable']*100<=sum(counts[k]for k in ('source','estimated','unavailable'))*5)


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self,request,fp,code,msg,headers,newurl):
        redirected=super().redirect_request(request,fp,code,msg,headers,newurl)
        if redirected and urlsplit(request.full_url).netloc!=urlsplit(newurl).netloc:redirected.remove_header('Authorization')
        return redirected


def publish(folder,token):
    require(token and len(token)>10,'ephemeral workflow token required')
    snapshot=read_previous(folder/'transportby-v1.json.gz')
    status=json.loads((folder/'status.json').read_text())
    validate(snapshot,status)
    require(token.encode()not in json_bytes(snapshot),'credential-like content must not be published')
    files={'timetable/transportby-v1.json.gz':(folder/'transportby-v1.json.gz').read_bytes(),
           'timetable/status.json':(folder/'status.json').read_bytes()}
    require(set(files)==ALLOWED)
    opener=build_opener(SafeRedirect())
    def api(path,method='GET',data=None):
        url='https://api.github.com/repos/'+REPOSITORY+path
        request=Request(url,data=None if data is None else json_bytes(data),method=method,
            headers={'User-Agent':'GomelBus-TransportBy-Collector','Accept':'application/vnd.github+json',
                     'Content-Type':'application/json','Authorization':'Bearer '+token})
        with opener.open(request,timeout=60)as response:return json.load(response)
    parent=api('/git/ref/heads/main')['object']['sha']
    old_tree=api('/git/commits/'+parent)['tree']['sha']
    tree=[]
    for path,raw in files.items():
        require(token.encode()not in raw)
        blob=api('/git/blobs','POST',{'content':base64.b64encode(raw).decode(),'encoding':'base64'})
        tree.append({'path':path,'mode':'100644','type':'blob','sha':blob['sha']})
    new_tree=api('/git/trees','POST',{'base_tree':old_tree,'tree':tree})
    commit=api('/git/commits','POST',{'message':'Update prepared Transport BY snapshot '+snapshot['snapshotId'][:12],
        'tree':new_tree['sha'],'parents':[parent]})
    api('/git/refs/heads/main','PATCH',{'sha':commit['sha'],'force':False})
    require(api('/git/ref/heads/main')['object']['sha']==commit['sha'],'publication ref not verified')
    return {'commit':commit['sha'],'snapshotId':snapshot['snapshotId'],'paths':sorted(files),'apk_published':False}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--folder',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(publish(args.folder,os.environ.get('GITHUB_TOKEN','')),indent=2))
