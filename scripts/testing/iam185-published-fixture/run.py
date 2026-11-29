"""Run the published IAM image with newly generated isolated fixture data."""
from pathlib import Path
import datetime
import hashlib
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

assert os.environ.get('GITHUB_ACTIONS')=='true' and os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted'
repo=Path(os.environ['FIXTURE_INFRA_REPO']).resolve()
iam=Path(os.environ['FIXTURE_IAM_SOURCE']).resolve()
expected='d96b3f6a286382394fe81d975c7429c4ce051931'
baseline=Path(os.environ['FIXTURE_IAM_BASELINE']).resolve()
baseline_sha='7cd2b02ef6f917fbab19e204431abce79ea76a85'
receipt_dir=Path(__file__).resolve().parent
image=os.environ['FIXTURE_BROKER_IMAGE']
sys.path.insert(0,str(repo/'scripts/rocketmq'))
from render import render

docker=['docker','--context','default']
project='iam-f05-sequential-oci-'+secrets.token_hex(6)
def run(args,timeout=30,env=None,check=True):
    result=subprocess.run(args,capture_output=True,text=True,timeout=timeout,env=env)
    if result.returncode and check:
        raise RuntimeError('fixture command failed '+args[0]+' '+str(result.returncode))
    return result
def dc(*args,**kw):
    return run(docker+list(args),**kw).stdout.strip()
def live_ids():
    return {
        'containers':sorted(dc('ps','-aq','--no-trunc').splitlines()),
        'networks':sorted(dc('network','ls','-q','--no-trunc').splitlines()),
        'volumes':sorted(dc('volume','ls','-q').splitlines()),
    }
def socket_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        return s.getsockname()[1]
assert dc('context','inspect','default','--format','{{.Endpoints.docker.Host}}').startswith('unix://')
assert dc('image','inspect',image,'--format','{{index .Config.Labels "org.fangcunmount.m1.fixture"}}')=='iam185-hosted'
assert dc('image','inspect',image,'--format','{{.Architecture}}')=='amd64'
before=live_ids()
receipt=dict(schema='iam-f05-sequential-history/v1',baseline_source=baseline_sha, iam_source=expected,image=image,source=subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip(),
             isolated=True,actual_business_verified=False)
exec(compile((receipt_dir/'process-proof.py').read_text(), 'process-proof.py','exec'))
with tempfile.TemporaryDirectory(prefix=project+'-') as raw:
    directory=Path(raw)
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=iam,text=True).strip()==expected
    assert not subprocess.check_output(['git','status','--porcelain'],cwd=iam)
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=baseline,text=True).strip()==baseline_sha
    assert not subprocess.check_output(['git','status','--porcelain'],cwd=baseline)
    receipt['baseline_sha256']=source_build(directory/'iam-baseline','./cmd/apiserver',baseline)
    oci_image=os.environ['FIXTURE_IAM_IMAGE']
    oci_manifest='sha256:79801d5f701baf2ecc1584e689e37d38f73d25afb4a25fa9f29f044390f4fb3f'
    oci_config='sha256:cc893c0e2e15dacc9ca81840034a447b92a55a0e520b61e6685880b498b9b680'
    assert oci_image=='ghcr.io/fangcunmount/iam@'+oci_manifest
    actual_image=json.loads(dc('image','inspect',oci_image,'--format','{{json .}}'))
    oci_id=actual_image['Id']
    assert oci_id in (oci_manifest,oci_config) and actual_image['Architecture']=='amd64' and actual_image['Os']=='linux'
    assert actual_image['Config']['User']=='www' and oci_image in actual_image['RepoDigests']
    assert actual_image['Config']['Labels']['org.opencontainers.image.revision']==expected
    receipt['iam_oci_image']=oci_image
    receipt['iam_oci_manifest']=oci_manifest
    receipt['apiserver_sha256']='1459c1d84d3926991937f87082ed37174a3582c6c1de29eef9feef3986c8bf41'
    config,data=directory/'config',directory/'data'
    (config/'tls').mkdir(parents=True);data.mkdir()
    accounts={role:{'username':'m1-dev-'+role,'password':secrets.token_hex(24)} for role in ('admin','inner','publisher','receiver')}
    templates=repo/'components/rocketmq'
    render(accounts,config,'127.0.0.1',templates)
    ca=directory/'ca.crt'
    run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=rocketmq-m1-fixture',
         '-addext','subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:nameserver,DNS:broker,DNS:mysql,DNS:mysql-restore-original,DNS:mysql-restore-history',
         '-keyout',str(config/'tls/server.key'),'-out',str(config/'tls/server.crt')])
    shutil.copyfile(config/'tls/server.crt',ca)
    reserved=set()
    while len(reserved)<6:
        reserved.add(socket_port())
    grpc,metrics,mysql_port,redis_port,image_http,image_grpc=sorted(reserved)
    mysql_tls=directory/'mysql-tls';mysql_tls.mkdir(mode=0o755)
    shutil.copyfile(config/'tls/server.crt',mysql_tls/'server.crt')
    shutil.copyfile(config/'tls/server.key',mysql_tls/'server.key')
    mysql_tls.chmod(0o755)
    for f in mysql_tls.iterdir():f.chmod(0o644)
    redis_password=secrets.token_hex(20)
    mysql_password=secrets.token_hex(20)
    proxy_path=config/'proxy.json'
    proxy=json.loads(proxy_path.read_text())
    proxy['grpcServerPort']=grpc
    proxy_path.write_text(json.dumps(proxy))
    dc('run','--rm','--user','0','--entrypoint','bash','--label','org.fangcunmount.m1.fixture='+project,
       '-v',str(config)+':/config','-v',str(data)+':/data',image,'-c',
       'mkdir -p /data/store /data/auth /data/logs /data/nameserver-logs; chown -R 3000:3000 /data /config; chmod 750 /config /config/tls; chmod 640 /config/broker.conf /config/proxy.json /config/tools.yml /config/tls/server.key')
    env={**os.environ,'ROCKETMQ_IMAGE':image,'ROCKETMQ_BIND_IP':'127.0.0.1','ROCKETMQ_GRPC_PORT':str(grpc),
         'ROCKETMQ_METRICS_PORT':str(metrics),'ROCKETMQ_DATA_ROOT':str(data),'ROCKETMQ_CONFIG_ROOT':str(config)}
    base=['compose','-p',project]
    spec=json.loads(dc(*base,'-f',str(templates/'docker-compose.yml'),'config','--format','json',env=env))
    spec.pop('name',None)
    for network in spec['networks'].values():
        network.pop('name',None)
    for service in spec['services'].values():
        service['restart']='no'
        service['pull_policy']='never'
    broker_service=spec['services']['broker']
    target='/home/rocketmq/store'
    matching=[item for item in broker_service['volumes'] if item['target']==target]
    assert len(matching)==1 and matching[0]['type']=='bind'
    broker_service['volumes'].remove(matching[0])
    broker_service['tmpfs']=[target+':rw,nosuid,nodev,size=1536m,uid=3000,gid=3000,mode=0700']
    (grpc_binding,)=[item for item in broker_service['ports'] if item['target']==8081]
    grpc_binding['target']=grpc
    broker_service['healthcheck']['test'][-1]=f'exec 3<>/dev/tcp/127.0.0.1/{grpc}'
    broker_service['ports'].extend([
        {'target':9080,'published':str(image_http),'protocol':'tcp','host_ip':'127.0.0.1'},
        {'target':9090,'published':str(image_grpc),'protocol':'tcp','host_ip':'127.0.0.1'},
    ])
    for port in spec['services']['broker']['ports']:
        assert port['host_ip']=='127.0.0.1'
    spec['services']['mysql']={
        'image':'docker.io/library/mysql@sha256:65ce0889751900d2dd5fc5aa5a5fb59073d401fc43df2eae6bd6afb18e7626dd',
        'environment':{'MYSQL_ROOT_PASSWORD':mysql_password,'MYSQL_ROOT_HOST':'%','MYSQL_DATABASE':'iam_test'},
        'ports':[f'127.0.0.1:{mysql_port}:3306'],'networks':['rocketmq'],'tmpfs':['/var/lib/mysql:size=768m'],
        'volumes':[str(mysql_tls)+':/m5-tls:ro'],
        'command':['--innodb-buffer-pool-size=128M','--skip-log-bin','--ssl-ca=/m5-tls/server.crt','--ssl-cert=/m5-tls/server.crt','--ssl-key=/m5-tls/server.key'], 'mem_limit':'960m','cpus':1,'pull_policy':'never',
        'healthcheck':{'test':['CMD-SHELL', 'MYSQL_PWD="$$MYSQL_ROOT_PASSWORD" mysql --protocol=TCP -h127.0.0.1 -uroot -N -e "SELECT 1"'],
                       'interval':'2s','timeout':'3s','retries':45},
    }
    for service in ("mysql-restore-original", "mysql-restore-history"):
        settings=json.loads(json.dumps(spec["services"]["mysql"]))
        settings.pop("ports")
        settings["volumes"].append(str(iam/"scripts/dbops/database-operation.sh")+":/review/database-operation.sh:ro")
        spec["services"][service]=settings
    spec["services"]["mysql"]["volumes"].append(str(iam/"scripts/dbops/database-operation.sh")+":/review/database-operation.sh:ro")
    spec['services']['redis']={
        'image':'docker.io/library/redis@sha256:db5f4f7bb77caf012de2902f3b4667ff020a9e6b67e4216a027b58f72ba90eb4','pull_policy':'never',
        'ports':[f'127.0.0.1:{redis_port}:6379'],'networks':['rocketmq'],'tmpfs':['/data:size=128m'],
        'command':['redis-server','--requirepass',redis_password,'--save','','--appendonly','no'],
        'healthcheck':{'test':['CMD','redis-cli','-a',redis_password,'ping'],'interval':'2s','timeout':'2s','retries':30},
    }
    for service in spec['services'].values():
        for binding in service.get('ports',()):
            if isinstance(binding, str):
                assert binding.startswith('127.0.0.1:')
            else:
                assert binding['host_ip']=='127.0.0.1'
    path=directory/'compose.json'
    path.write_text(json.dumps(spec))
    compose=docker+base+['-f',str(path)]
    started=time.monotonic()
    try:
        regular_services=[name for name in spec['services'] if not name.startswith('mysql-restore-')]
        run(compose+['up','-d','--wait','--wait-timeout','120',*regular_services],timeout=140)
        receipt['ready_seconds']=round(time.monotonic()-started,2)
        ctx=ssl.create_default_context(cafile=str(ca))
        ctx.set_alpn_protocols(['h2'])
        with socket.create_connection(('127.0.0.1',grpc),5) as tcp, ctx.wrap_socket(tcp,server_hostname='127.0.0.1') as channel:
            assert channel.selected_alpn_protocol()=='h2'
            receipt['alpn']=channel.selected_alpn_protocol()
            receipt['tls_version']=channel.version()
            receipt['peer_sha256']=hashlib.sha256(channel.getpeercert(binary_form=True)).hexdigest()
        try:
            with socket.create_connection(('127.0.0.1',grpc),5) as tcp,ctx.wrap_socket(tcp,server_hostname='wrong.m1.invalid'):
                raise RuntimeError('unexpected TLS identity match')
        except ssl.SSLCertVerificationError:
            receipt['incorrect_identity_rejected']=True
        receipt['loopback_only']=True
        upstream=json.loads((templates/'serverd-routes-readable-v3.json').read_text())
        route=next(row for row in upstream['routes'] if row['id']=='iam-authz-iam')
        manifest={key:upstream[key] for key in ('version','topic_options','group_options')}
        manifest.update(routes=[route],accounts={
          'publisher':{'owner':'iam.mysql','publish':[route['id']],'subscriptions':[route['id']]},
        })
        creds=directory/'broker-credentials.json'
        creds.write_text(json.dumps(accounts));creds.chmod(0o600)
        manifest_file=directory/'fixture-routes.json'
        manifest_file.write_text(json.dumps(manifest))
        broker=dc(*base,'-f',str(path),'ps','-q','broker')
        broker_name=dc('inspect','--format','{{.Name}}',broker).removeprefix('/')
        assert broker_name==project+'-broker-1'
        assert run(['docker','context','show']).stdout.strip()=='default'
        print('owned Broker TLS and loopback ports ready',file=sys.stderr,flush=True)
        provision=run(['python3',str(repo/'scripts/rocketmq/provision.py'),'--container',broker_name,
                     '--project',project,'--manifest',str(manifest_file),'--credentials',str(creds)],timeout=220,check=False)
        (receipt_dir/'provision.log').write_text(provision.stdout+provision.stderr)
        assert provision.returncode==0
        receipt['provision']=json.loads(provision.stdout)
        assert receipt['provision']['verified']
        publisher=directory/'app-publisher.json'
        publisher.write_text(json.dumps(accounts['publisher']));publisher.chmod(0o600)
        print('owned Broker route provisioned',file=sys.stderr,flush=True)
        process_proof(directory,compose,broker_name,route,publisher,ca,mysql_tls,mysql_port,redis_port,mysql_password,redis_password,grpc,image_http,image_grpc)
    finally:
        result=run(compose+['down','-v','--remove-orphans','--timeout','25'],timeout=65,check=False)
        receipt['compose_down']=result.returncode==0
        receipt['existing_objects_unchanged']={key:value==live_ids()[key] for key,value in before.items()}
        # The initialization container could change ownership only inside this
        # directory. Restore the caller's ability to remove its own fixture.
        dc('run','--rm','--user','0','--entrypoint','bash','--label','org.fangcunmount.m1.fixture='+project,
           '-v',str(directory)+':/owned',image,'-c',f'chown -R {os.getuid()}:{os.getgid()} /owned; chmod -R u+rwX /owned')
        receipt['at']=datetime.datetime.now(datetime.timezone.utc).isoformat()
        (receipt_dir/'receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
assert receipt['compose_down'] and all(receipt['existing_objects_unchanged'].values())
assert not directory.exists()
print(json.dumps(receipt))
