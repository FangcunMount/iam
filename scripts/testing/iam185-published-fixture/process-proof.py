def source_build(path, target, source=None):
    cmd = ['go', '-C', str(source or iam), 'build', '-trimpath', '-o', str(path), target]
    build_env = {k:v for k,v in os.environ.items() if not k.startswith(('MYSQL_', 'IAM_', 'RM_IAM_', 'REDIS_'))}
    result = run(cmd, timeout=180, env={**build_env, 'GOWORK':'off'}, check=False)
    if result.returncode:
        (receipt_dir/'build.log').write_text(result.stdout+result.stderr)
        raise RuntimeError('source build failed')
    return hashlib.file_digest(path.open('rb'), 'sha256').hexdigest()

def issue_service_tls(directory):
    p = directory/'services-tls'
    p.mkdir(mode=0o700)
    key, ca = p/'ca.key', p/'ca.crt'
    run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=owned-m1-development-ca',
         '-keyout',str(key),'-out',str(ca),'-addext','basicConstraints=critical,CA:TRUE'])
    names = {'iam':'iam-apiserver.svc','api':'qs-apiserver.svc','collection':'qs-collection-server.svc','worker':'qs-worker.svc'}
    result = {'ca':ca}
    for i,(role,name) in enumerate(names.items(),1):
        cert, priv, csr, ext = (p/f'{role}.{suffix}' for suffix in ('crt','key','csr','ext'))
        run(['openssl','req','-newkey','rsa:2048','-nodes','-subj',f'/OU=QS/CN={name}','-keyout',str(priv),'-out',str(csr)])
        ext.write_text(f'basicConstraints=CA:FALSE\nsubjectAltName=IP:127.0.0.1,DNS:{name},DNS:localhost\nextendedKeyUsage=serverAuth,clientAuth\n')
        run(['openssl','x509','-req','-in',str(csr),'-CA',str(ca),'-CAkey',str(key),'-set_serial',str(i),
             '-days','1','-extfile',str(ext),'-out',str(cert)])
        result[role] = cert, priv
    return result


def process_proof(directory, compose, broker_name, route, creds_path, ca, mysql_tls, mysql_port, redis_port, mysql_password, redis_password, grpc, image_http, image_grpc):
    import re
    import yaml
    import urllib.request
    import urllib.error
    migrate_pw, runtime_pw = secrets.token_hex(24), secrets.token_hex(24)
    sql_command = compose+['exec','-T','mysql','sh','-c','MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql --protocol=TCP -h127.0.0.1 -uroot -N -B --ssl-mode=REQUIRED iam_test']
    active_mysql = "mysql"

    def sql_bytes(query, service=None):
        result = subprocess.run([service or active_mysql if x=='mysql' else x for x in sql_command], input=query.encode(), capture_output=True, timeout=12)
        if result.returncode:
            raise RuntimeError('fixture database SQL failed')
        return result.stdout

    def sql(query, service=None):
        return sql_bytes(query, service).decode().strip()
    receipt['mysql_version'] = sql('SELECT VERSION()')
    assert receipt['mysql_version']=='8.0.36'
    server = sql('SELECT @@server_uuid')
    assert sql("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA='iam_test'")=='0'
    sql(f"CREATE USER 'bootstrap_fixture'@'%' IDENTIFIED BY '{migrate_pw}' REQUIRE SSL; "
        "GRANT SELECT,INSERT,UPDATE,DELETE,CREATE,ALTER,DROP,INDEX,REFERENCES,TRIGGER,EXECUTE,EVENT,"
        "CREATE TEMPORARY TABLES,SHOW VIEW ON iam_test.* TO 'bootstrap_fixture'@'%'; "
        f"CREATE USER 'runtime_fixture'@'%' IDENTIFIED BY '{runtime_pw}' REQUIRE SSL; "
        "GRANT SELECT,INSERT,UPDATE,DELETE ON iam_test.* TO 'runtime_fixture'@'%';")
    migrate_grants = sql("SHOW GRANTS FOR 'bootstrap_fixture'@'%'").splitlines()
    runtime_grants = sql("SHOW GRANTS FOR 'runtime_fixture'@'%'").splitlines()
    assert len(migrate_grants)==len(runtime_grants)==2
    assert all('GRANT USAGE ON *.*' in row[0] and ' ON `iam_test`.* ' in row[1] for row in (migrate_grants,runtime_grants))
    assert runtime_grants[1].startswith('GRANT SELECT, INSERT, UPDATE, DELETE ON ')
    process_dir = directory/'app'
    process_dir.mkdir()
    (process_dir/'configs').symlink_to(iam/'configs')
    (process_dir/'keys').mkdir()
    allowed={'PATH','HOME','TMPDIR','USER','LOGNAME','LANG','LC_ALL','GOPATH','GOCACHE','GOMODCACHE'}
    service_env={key:value for key,value in os.environ.items() if key in allowed}
    overlay=directory/'go-overlay.json'
    overlay.write_text(json.dumps({'Replace':{str(iam/'internal/pkg/migration/owned_f05_upgrade_test.go'):str(receipt_dir/'upgrade_test.go')}}))
    overlay.chmod(0o600)
    migrate_env=dict(service_env, GOWORK='off', GOFLAGS='-mod=readonly', IAM_TEST_SCOPE='isolated-local-compose',
                     IAM_TEST_PORT=str(mysql_port),IAM_TEST_CA=str(mysql_tls/'server.crt'),
                     IAM_TEST_MIGRATE_PASSWORD=migrate_pw,IAM_TEST_SERVER_UUID=server)
    def install_version(version):
        cmd=['go','test','-overlay',str(overlay),'-run','^TestOwnedIAMUpgradeFixture$','-count=1','-v','./internal/pkg/migration']
        result=subprocess.run(cmd,cwd=iam,env=dict(migrate_env,IAM_TEST_STAGE=str(version)),timeout=180,text=True,capture_output=True)
        (receipt_dir/f'migration-{version}.log').write_text((result.stdout+result.stderr).replace(migrate_pw,'[fixture credential]'))
        assert result.returncode==0 and 'IAM_OWNED_UPGRADE_PHASE_COMPLETE '+str(version) in result.stdout
        assert sql('SELECT version,dirty FROM schema_migrations')==f'{version}\t0'

    archive_row = "SELECT SHA2(CONCAT_WS(':',id,HEX(producer),HEX(message_id),HEX(destination),HEX(event_type),HEX(schema_version),HEX(scope),HEX(content_type),HEX(occurred_at),HEX(payload),HEX(fingerprint),state,next_attempt_at,IFNULL(HEX(claim_token),'NULL'),IFNULL(lease_until,'NULL'),version,attempt_count,last_error_code,transport_confirmed_at,created_at,failure_count,updated_at),256) FROM "
    def legacy_hashes(table="domain_event_outbox"):
        data=sql("SELECT SHA2(CONCAT_WS(':',id,HEX(event_id),HEX(event_type),HEX(aggregate_type),HEX(aggregate_id),HEX(topic_name),HEX(payload_json),status,attempt_count,next_attempt_at,IFNULL(HEX(last_error),'NULL'),created_at,updated_at,published_at),256) FROM "+table+" ORDER BY id").splitlines()
        assert len(data)==2 and all(len(item)==64 for item in data)
        return data

    install_version(44)
    print('synthetic schema 44 fixture ready',file=sys.stderr,flush=True)
    legacy=legacy_hashes()
    standard=sql(archive_row+'rm_outbox')
    assert len(standard)==64
    assert sql("START TRANSACTION; INSERT INTO rm_tx_binding(owner,store_id,writer_epoch,schema_version) VALUES('iam.mysql','iam-f05-full','proof-1',1); "
               "UPDATE iam_authz_message_protocol SET protocol_type='transaction',store_id='iam-f05-full',writer_epoch='proof-1',route_revision='m3-1',generation=2 "
               "WHERE owner='iam.mysql' AND protocol_type='outbox' AND generation=1; SELECT ROW_COUNT(); COMMIT;")=='1'
    binding=sql("SELECT owner,store_id,writer_epoch,schema_version FROM rm_tx_binding; "
                "SELECT owner,protocol_type,store_id,writer_epoch,route_revision,generation FROM iam_authz_message_protocol;")
    assert binding=='iam.mysql\tiam-f05-full\tproof-1\t1\niam.mysql\ttransaction\tiam-f05-full\tproof-1\tm3-1\t2'
    install_version(45)
    print('synthetic schema 45 fixture ready',file=sys.stderr,flush=True)
    assert sql("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('iam_fresh_bootstrap_journal','iam_bootstrap_policy_notification')")=='0'
    assert legacy_hashes()==legacy and sql(archive_row+'rm_outbox')==standard
    assert sql("SELECT COUNT(*) FROM domain_event_outbox WHERE status='published' AND published_at IS NOT NULL; "
               "SELECT COUNT(*) FROM rm_outbox WHERE state='published' AND transport_confirmed_at IS NOT NULL; "
               "SELECT COUNT(*) FROM rm_tx_request; SELECT COUNT(*) FROM rm_tx_execution; SELECT COUNT(*) FROM rm_tx_witness;")=='2\n1\n0\n0\n0'
    receipt.update(migrations=[44,45],binding_readback=True,historical_legacy_sha256=legacy,
                   historical_standard_sha256=standard,fixture_legacy_delivery_simulated=True)
    ports=[]
    while len(ports)<4:
        candidate=socket_port()
        if candidate not in ports and candidate not in (grpc,mysql_port,redis_port,image_http,image_grpc):
            ports.append(candidate)
    http, https, grpc_service, grpc_health = ports
    cfg=yaml.safe_load((iam/'configs/apiserver.dev.yaml').read_text())
    cfg['insecure'].update({'bind-address':'127.0.0.1','bind-port':http})
    cfg['secure'].update({'bind-address':'127.0.0.1','bind-port':https,
                         'tls':{'cert-file':str(mysql_tls/'server.crt'),'private-key-file':str(mysql_tls/'server.key')}})
    cfg['grpc'].update({'bind-address':'127.0.0.1','bind-port':grpc_service,'healthz-port':grpc_health})
    cfg['grpc']['mtls'].update({'cert-file':str(mysql_tls/'server.crt'),'key-file':str(mysql_tls/'server.key'),
                              'ca-file':str(mysql_tls/'server.crt'),'enable-auto-reload':False})
    cfg['tls'].update(cert=str(mysql_tls/'server.crt'),key=str(mysql_tls/'server.key'))
    cfg['mysql'].update(host=f'127.0.0.1:{mysql_port}',username='runtime_fixture',password=runtime_pw,
                        database='iam_test',**{'tls-mode':'VERIFY_IDENTITY','tls-ca-file':str(mysql_tls/'server.crt'),'log-level':1})
    cfg['migration'].update(enabled=False,database='iam_test')
    cfg['redis']['cache'].update(host='127.0.0.1',port=redis_port,username='default',password=redis_password,
                                **{'enable-logging':False})
    cfg['idp']['encryption-key']=secrets.token_hex(32)
    cfg['jwks'].update(keys_dir=str(process_dir/'keys'),auto_init=True)
    cfg['suggest']['enable']=False
    cfg['debug']['cache_governance']['enabled']=False
    cfg['log'].update({'enable-color':False,'enable-level-output':False,'output-paths':['stdout']})
    route_path=process_dir/'route.json'
    route_fields={'topic','subscription','message_type','owner','route_revision','physical_topic','consumer_group','naming_scheme'}
    route_path.write_text(json.dumps({'version':3,'routes':[{k:route[k] for k in route_fields}]}))
    cfg['messaging'].update(endpoint=f'127.0.0.1:{grpc}',credentials_file=str(creds_path),ca_file=str(ca),
                            routes_file=str(route_path),instance_id='iam-primary-1',publish_enabled=True,
                            transactions={'iam.mysql':{'store_id':'iam-f05-full','writer_epoch':'proof-1','route_revision':'m3-1'}})
    app_tls=issue_service_tls(directory)
    cfg['grpc']['mtls'].update({'cert-file':str(app_tls['iam'][0]),'key-file':str(app_tls['iam'][1]),'ca-file':str(app_tls['ca'])})
    cfgpath=process_dir/'apiserver.yaml'
    cfgpath.write_text(yaml.safe_dump(cfg))
    cfgpath.chmod(0o600)
    api_command=[str(directory/'iam-apiserver'),'--config',str(cfgpath)]
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def ready(child, http_port=http):
        last = None
        for _ in range(110):
            if child.poll() is not None:
                raise RuntimeError('apiserver exited before readiness')
            try:
                with opener.open(f'http://127.0.0.1:{http_port}/readyz',timeout=1.5) as response:
                    if response.status==200:
                        return json.loads(response.read(65536))
            except (OSError, urllib.error.URLError, ValueError) as err:
                last=type(err).__name__
            time.sleep(0.35)
        raise RuntimeError('apiserver readiness deadline: '+str(last))
    def offset_progress():
        cmd=docker+['exec',broker_name,'java','-Xms32m','-Xmx128m','-cp','/opt/rocketmq/conf:/opt/rocketmq/lib/*',
             'org.apache.rocketmq.tools.command.MQAdminStartup','consumerProgress','-n','nameserver:9876',
             '-g',route['consumer_group'],'-t',route['physical_topic']]
        result=run(cmd,timeout=35,check=False)
        (receipt_dir/'consumer-progress.log').write_text(result.stdout+result.stderr)
        rows=[]
        for line in result.stdout.splitlines():
            fields=line.split()
            if len(fields)>=7 and fields[0]==route['physical_topic'] and all(re.fullmatch(r'-?[0-9]{1,12}',v) for v in fields[2:7]):
                rows.append(list(map(int,fields[2:7])))
        return rows
    call_policy=['grpcurl','-cacert',str(app_tls['ca']),'-cert',str(app_tls['api'][0]),'-key',str(app_tls['api'][1]),
                  '-import-path',str(iam/'api/grpc'),'-proto','iam/authz/v4/authz.proto',
                  '-d','{}',f'127.0.0.1:{grpc_service}','iam.authz.v4.AuthorizationService/GetCommittedPolicyVersion']

    fixture=directory/'iam-oci-input'
    fixture.mkdir(mode=0o755)
    fixture.chmod(0o755)
    files={
        'mysql-ca.crt': mysql_tls/'server.crt', 'rocketmq-ca.crt': ca,
        'iam.crt': app_tls['iam'][0], 'iam.key': app_tls['iam'][1], 'service-ca.crt': app_tls['ca'],
        'https.key': mysql_tls/'server.key', 'credentials.json': creds_path, 'route.json': route_path,
    }
    for name,source in files.items():
        shutil.copyfile(source,fixture/name)
        (fixture/name).chmod(0o644)
    image_cfg=yaml.safe_load(yaml.safe_dump(cfg))
    image_cfg['insecure'].update({'bind-address':'0.0.0.0','bind-port':9080})
    image_cfg['secure'].update({'bind-address':'0.0.0.0','bind-port':9444,
        'tls':{'cert-file':'/fixture/mysql-ca.crt','private-key-file':'/fixture/https.key'}})
    image_cfg['grpc'].update({'bind-address':'0.0.0.0','bind-port':9090,'healthz-port':9091})
    image_cfg['grpc']['mtls'].update({'cert-file':'/fixture/iam.crt','key-file':'/fixture/iam.key',
                                    'ca-file':'/fixture/service-ca.crt'})
    image_cfg['tls'].update(cert='/fixture/mysql-ca.crt',key='/fixture/https.key')
    image_cfg['mysql'].update(host='mysql:3306',**{'tls-ca-file':'/fixture/mysql-ca.crt'})
    image_cfg['redis']['cache'].update(host='redis',port=6379)
    image_cfg['messaging'].update(endpoint=f'127.0.0.1:{grpc}',credentials_file='/fixture/credentials.json',
        ca_file='/fixture/rocketmq-ca.crt',routes_file='/fixture/route.json')
    image_cfg['jwks']['keys_dir']='/app/data/keys'
    image_cfgpath=fixture/'apiserver.yaml'
    image_cfgpath.write_text(yaml.safe_dump(image_cfg))
    image_cfgpath.chmod(0o644)
    broker_state=json.loads(dc('container','inspect',broker_name))[0]
    assert broker_state['Config']['Labels']['com.docker.compose.project']==project
    (network_name,)=broker_state['NetworkSettings']['Networks']
    network,=json.loads(dc('network','inspect',network_name))
    assert network_name==project+'_rocketmq'
    assert network['Labels']['com.docker.compose.project']==project
    assert network['Labels']['com.docker.compose.network']=='rocketmq'
    network_id=network['Id']
    assert broker_state['NetworkSettings']['Networks'][network_name]['NetworkID']==network_id
    bindings=broker_state['HostConfig']['PortBindings']
    for port, expected in ((9080,image_http),(9090,image_grpc)):
        assert bindings[f'{port}/tcp']==[{'HostIp':'127.0.0.1','HostPort':str(expected)}]
    assert all(binding['HostIp']=='127.0.0.1' for values in bindings.values() for binding in values)
    broker_id=broker_state['Id']
    receipt['iam_oci_fixture_network_owned']=True
    receipt['iam_oci_shared_only_fixture_broker_namespace']=True

    def jwks_sha256(http_port=http):
        with opener.open(f'http://127.0.0.1:{http_port}/.well-known/jwks.json',timeout=3) as response:
            keys=json.loads(response.read(65536))['keys']
        assert len(keys)==1 and keys[0]['kty']=='RSA' and 'd' not in keys[0]
        return hashlib.sha256(json.dumps(keys,sort_keys=True,separators=(',',':')).encode()).hexdigest()

    def verify_runtime(stage,standard_table,legacy_table,result):
        assert result['components']['domain_event_outbox']['status']=='ok'
        assert result['components']['message_transaction']['status']=='ok'
        image_policy=[*call_policy[:-2],f'127.0.0.1:{image_grpc}',call_policy[-1]]
        policy=subprocess.run(image_policy,cwd=process_dir,env=service_env,timeout=10,text=True,capture_output=True)
        (receipt_dir/f'{stage}-policy.json').write_text(policy.stdout)
        assert policy.returncode==0 and int(json.loads(policy.stdout)['policyVersion'])==4
        assert legacy_hashes(legacy_table)==legacy and sql(archive_row+standard_table)==standard
        assert sql("SELECT COUNT(*) FROM rm_tx_request; SELECT COUNT(*) FROM rm_tx_execution; SELECT COUNT(*) FROM rm_tx_witness;")=='0\n0\n0'
        progress=offset_progress()
        assert len(progress)==1 and progress[0][1:4]==[0,0,0]
        jwks=jwks_sha256(image_http)
        assert jwks==receipt['stages']['main-before']['fixture_public_jwks_sha256']
        return {'ready_http':200,'policy_version':4,'mtls':True,'broker_queue_rows':len(progress),
                'new_notifications':0,'fixture_public_jwks_sha256':jwks}

    def observe_image(stage,standard_table,legacy_table="domain_event_outbox",expected_refusal=None):
        image_cfg["mysql"]["host"]=active_mysql+":3306"
        image_cfgpath.write_text(yaml.safe_dump(image_cfg))
        name=project+'-'+stage
        label='org.fangcunmount.f05.fixture'
        command=('run','-d','--pull=never','--platform','linux/amd64','--name',name,'--label',f'{label}={project}',
                 '--network',f'container:{broker_id}','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                 '--no-healthcheck','--mount',f'type=volume,src={key_volume},dst=/app/data/keys,volume-nocopy',
                 '--tmpfs','/home/www/.cache:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                 '--tmpfs','/home/www/logs:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                 '--tmpfs','/tmp:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                 '--mount',f'type=bind,src={fixture},dst=/fixture,readonly',
                 '--entrypoint','/app/apiserver',oci_image,
                 '--config','/fixture/apiserver.yaml')
        cid=dc(*command,timeout=25)
        def state():
            item,=json.loads(dc('container','inspect',cid))
            assert item['Id']==cid and item['Config']['Labels'][label]==project and item['Image']==oci_id
            return item
        class Process:
            def poll(self):
                info=state()['State']
                return None if info['Running'] else info['ExitCode']
        try:
            item=state()
            assert item['Config']['User']=='www' and item['HostConfig']['ReadonlyRootfs']
            keys,=[mount for mount in item['Mounts'] if mount['Destination']=='/app/data/keys']
            assert keys['Type']=='volume' and keys['Name']==key_volume and keys['RW']
            assert item['HostConfig']['NetworkMode']==f'container:{broker_id}'
            assert not item['HostConfig']['PortBindings']
            if expected_refusal is None:
                raw=dc('exec',cid,'/bin/sh','-ec','id -u; id -g; sha256sum /app/apiserver')
                uid,gid,digest=raw.splitlines()
                assert uid==gid=='2000' and digest.split()[0]==receipt['apiserver_sha256']
                facts=verify_runtime(stage,standard_table,legacy_table,ready(Process(),image_http))
                receipt.setdefault('stages',{})[stage]=dict(facts,oci_image=oci_image,uid=2000,gid=2000)
            else:
                deadline=time.monotonic()+22
                process=Process()
                while process.poll() is None and time.monotonic()<deadline:
                    time.sleep(0.35)
                assert process.poll()==1
        finally:
            if state()['State']['Running']:
                dc('stop','--time','25',cid,timeout=32)
            terminal=state()['State']
            assert not terminal['Running']
            logs=run(docker+['logs','--tail','180',cid],timeout=12,check=False)
            (receipt_dir/f'{stage}.log').write_text(logs.stdout+logs.stderr)
            dc('rm',cid)
        if expected_refusal is None:
            assert terminal['ExitCode']==0
            receipt['stages'][stage]['exit']=0
        else:
            assert expected_refusal in logs.stdout+logs.stderr
            receipt.setdefault('stages',{})[stage]=dict(refused=True,exit=1,reason=expected_refusal,oci_image=oci_image)

    def observe(stage, binary, table):
        with (receipt_dir/f'{stage}.log').open('xb') as log:
            command=[str(directory/binary),*api_command[1:]]
            child=subprocess.Popen(command,cwd=process_dir,env=service_env,stdout=log,stderr=subprocess.STDOUT)
            try:
                result=ready(child)
                assert result['components']['domain_event_outbox']['status']=='ok'
                assert result['components']['message_transaction']['status']=='ok'
                policy=subprocess.run(call_policy,cwd=process_dir,env=service_env,timeout=10,text=True,capture_output=True)
                (receipt_dir/f'{stage}-policy.json').write_text(policy.stdout)
                assert policy.returncode==0 and int(json.loads(policy.stdout)['policyVersion'])==4
                assert legacy_hashes(table)==legacy and sql(archive_row+"rm_outbox")==standard
                assert sql("SELECT COUNT(*) FROM rm_tx_request; SELECT COUNT(*) FROM rm_tx_execution; SELECT COUNT(*) FROM rm_tx_witness;")=='0\n0\n0'
                progress=offset_progress()
                assert not any(any(value!=0 for value in row[1:4]) for row in progress)
                receipt.setdefault('stages',{})[stage]={'ready_http':200,'policy_version':4,'mtls':True,
                                                       'broker_queue_rows':len(progress),'new_notifications':0,
                                                       'fixture_public_jwks_sha256':jwks_sha256()}
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    exit_code=child.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
                    raise RuntimeError('apiserver shutdown timed out')
            assert exit_code==0
            receipt['stages'][stage]['exit']=exit_code

    observe('main-before','iam-baseline','domain_event_outbox')
    key_volume=project+'-jwks'
    fixture_label='org.fangcunmount.f05.fixture'
    assert dc('volume','create','--label',f'{fixture_label}={project}',key_volume)==key_volume
    try:
        assert len(list((process_dir/'keys').glob('*.pem')))==1
        dc('run','--rm','--pull=never','--platform','linux/amd64','--network','none',
           '--read-only','--user','0','--entrypoint','/bin/sh','--label',f'{fixture_label}={project}',
           '--mount',f'type=bind,src={process_dir/"keys"},dst=/source,readonly',
           '--mount',f'type=volume,src={key_volume},dst=/keys,volume-nocopy',oci_image,
           '-ec','umask 077; cp /source/*.pem /keys/; chmod 700 /keys; chmod 600 /keys/*.pem; chown 2000:2000 /keys /keys/*.pem')
        layouts = []
        legacy_original, legacy_history = "domain_event_outbox", "iam_domain_event_outbox_history"
        standard_original, standard_history = "rm_outbox", "iam_rm_outbox_history"
        names = (legacy_original, legacy_history, standard_original, standard_history)
        sql_names = ",".join(f"'{name}'" for name in names)

        def verify_layout(stage, standard_table, legacy_table):
            actual = sql("SELECT TABLE_NAME,TABLE_TYPE FROM information_schema.TABLES "
                         "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN (" + sql_names + ") ORDER BY TABLE_NAME")
            assert set(actual.splitlines()) == {f"{table}\tBASE TABLE" for table in (standard_table, legacy_table)}
            assert sql("SELECT version,dirty FROM schema_migrations") == "45\t0"
            assert sql("SELECT owner,store_id,writer_epoch,schema_version FROM rm_tx_binding; "
                       "SELECT owner,protocol_type,store_id,writer_epoch,route_revision,generation FROM iam_authz_message_protocol;")==binding
            observe_image(stage, standard_table, legacy_table)
            print(f'{stage} startup and mTLS verified',file=sys.stderr,flush=True)
            layouts.append(dict(stage=stage, standard_table=standard_table, legacy_table=legacy_table,
                                original_history_bytes=True, original_transaction_binding=True,
                                clean_ledger=45, objects_are_base_tables=True))

        def run_db_operation(service, operation, filename, stamp):
            script = (
                'umask 077; mkdir -p /tmp/protected; test ! -L /tmp/protected; '
                'export MYSQL_PASSWORD="$MYSQL_ROOT_PASSWORD" MYSQL_HOST=localhost MYSQL_USERNAME=root MYSQL_TLS_MODE=DISABLED; '
                'export MYSQL_DBNAME=iam_test IAM_DB_OPS_OPERATION="$1" IAM_DB_OPS_BACKUP_DIR=/tmp/protected '
                'IAM_DB_OPS_TIMESTAMP="$2" IAM_DB_OPS_BACKUP_NAME="$3"; exec bash /review/database-operation.sh'
            )
            called=subprocess.run(compose+["exec","-T",service,"bash","-ce",script,"fixture",operation,stamp,filename],
                                  capture_output=True,text=True,timeout=75)
            logs=(called.stdout+called.stderr).replace(mysql_password,"[fixture credential]")
            (receipt_dir/f"{service}-{operation}-{stamp}.log").write_text(logs)
            assert called.returncode==0, (service,operation,called.returncode)

        def snapshot_tables(service):
            names=sql("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() ORDER BY TABLE_NAME",service)
            tables={}
            for name in names.splitlines():
                assert re.fullmatch(r"[a-z0-9_]+",name)
                definition=sql(f"SHOW CREATE TABLE `{name}`",service)
                columns=sql("SELECT COLUMN_NAME,ORDINAL_POSITION,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT,"
                            "CHARACTER_SET_NAME,COLLATION_NAME,EXTRA FROM information_schema.COLUMNS "
                            f"WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='{name}' ORDER BY ORDINAL_POSITION",service)
                ordinals=",".join(str(i) for i in range(1,len(columns.splitlines())+1))
                rows=sql_bytes(f"SELECT * FROM `{name}` ORDER BY {ordinals}",service)
                ddl=re.sub(r" CHARACTER SET utf8mb4(?= COLLATE utf8mb4_unicode_ci)","",definition)
                tables[name]=dict(
                    ddl_sha256=hashlib.sha256(definition.encode()).hexdigest(),
                    semantic_ddl_sha256=hashlib.sha256(ddl.encode()).hexdigest(),
                    columns_sha256=hashlib.sha256(columns.encode()).hexdigest(),
                    rows_sha256=hashlib.sha256(rows).hexdigest(),
                    count=int(sql(f"SELECT COUNT(*) FROM `{name}`",service)),
                )
            assert len(tables)>20
            return tables

        def verify_full_restore(layout, service, standard_table, legacy_table, stamp):
            nonlocal active_mysql
            assert active_mysql=="mysql" and service.startswith("mysql-restore-")
            assert sql("SELECT VERSION()",service)=="8.0.36"
            assert sql("SELECT @@server_uuid",service)!=server
            assert sql("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()",service)=="0"
            assert sql("SELECT COUNT(*) FROM information_schema.INNODB_TRX")=="0"
            expected=snapshot_tables("mysql")
            filename="iam_backup_"+stamp+".sql.gz"
            run_db_operation("mysql","backup",filename,stamp)
            archive=subprocess.check_output(compose+["exec","-T","mysql","cat","/tmp/protected/"+filename],timeout=45)
            assert archive.startswith(b"\x1f\x8b") and len(archive)>3000
            (receipt_dir/f"{layout}.sql.gz").write_bytes(archive)
            subprocess.run(compose+["exec","-T",service,"bash","-ce",
                           'umask 077; mkdir -p /tmp/protected; cat > "/tmp/protected/$1"', "fixture", filename],
                           input=archive,check=True,timeout=35)
            remote_digest=subprocess.check_output(compose+["exec","-T",service,"sha256sum","/tmp/protected/"+filename],
                                                  text=True,timeout=15).split()[0]
            assert remote_digest==hashlib.sha256(archive).hexdigest()
            run_db_operation(service,"restore",filename,stamp)
            actual=snapshot_tables(service)
            (receipt_dir/f'{layout}-comparison.json').write_text(json.dumps({'source':expected,'restored':actual},indent=2)+'\n')
            assert set(expected)==set(actual)
            acceptable=[]
            for name,original in expected.items():
                restored=actual[name]
                assert all(restored[key]==original[key] for key in ("semantic_ddl_sha256","columns_sha256","rows_sha256","count")), name
                if original["ddl_sha256"]!=restored["ddl_sha256"]:
                    acceptable.append(name)
            sql(f"CREATE USER 'runtime_fixture'@'%' IDENTIFIED BY '{runtime_pw}' REQUIRE SSL; "
                "GRANT SELECT,INSERT,UPDATE,DELETE ON iam_test.* TO 'runtime_fixture'@'%';",service)
            active_mysql=service
            try:
                verify_layout(layout,standard_table,legacy_table)
            finally:
                active_mysql="mysql"
            receipt.setdefault("full_restores",{})[layout]=dict(
                compared_tables=len(expected), archive_sha256=remote_digest, original_ddl_format_changes=acceptable,
                independent_mysql_instance=True, actual_amd64_oci_boot=True, original_payload_unchanged=True,
                source_fingerprints=expected, restored_fingerprints=actual,
            )
        def restore_separately(layout, service, standard_table, legacy_table, stamp):
            run(compose+['up','-d','--no-deps','--wait','--wait-timeout','90',service],timeout=105)
            try:
                verify_full_restore(layout,service,standard_table,legacy_table,stamp)
            finally:
                run(compose+['stop','--timeout','20',service],timeout=35)

        verify_layout("candidate-original", standard_original, legacy_original)
        restore_separately("restored-original","mysql-restore-original",standard_original,legacy_original,"20261119_213001")
        sql(f"RENAME TABLE {legacy_original} TO {legacy_history}")
        verify_layout("candidate-legacy-first", standard_original, legacy_history)
        sql(f"RENAME TABLE {standard_original} TO {standard_history}")
        verify_layout("candidate-both-historical", standard_history, legacy_history)
        restore_separately("restored-history","mysql-restore-history",standard_history,legacy_history,"20261119_213002")
        assert sql(f"UPDATE {standard_history} SET state='pending',updated_at=updated_at; SELECT ROW_COUNT()")=="1"
        observe_image("candidate-both-pending", standard_history, legacy_history,
                      expected_refusal="message handoff would leave unfinished records without their owner")
        assert sql(f"UPDATE {standard_history} SET state='published',updated_at=updated_at; SELECT ROW_COUNT()")=="1"
        sql(f"RENAME TABLE {legacy_history} TO {legacy_original}")
        verify_layout("candidate-only-standard-historical", standard_history, legacy_original)
        receipt["sequential_layouts"] = layouts
    finally:
        volume,=json.loads(dc('volume','inspect',key_volume))
        assert volume['Name']==key_volume and volume['Labels'][fixture_label]==project
        assert dc('volume','rm',key_volume)==key_volume
        receipt['owned_fixture_jwks_volume_removed']=True
    with (receipt_dir/'main-history-refused.log').open('xb') as log:
        child=subprocess.Popen([str(directory/'iam-baseline'),*api_command[1:]],cwd=process_dir,env=service_env,stdout=log,stderr=subprocess.STDOUT)
        try:
            code=child.wait(timeout=25)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=10)
            raise RuntimeError('baseline unexpectedly accepted the archive name')
    assert code==1 and 'rm_outbox' in (receipt_dir/'main-history-refused.log').read_text()
    receipt['main_refused_archive_name']=True
    sql('RENAME TABLE iam_rm_outbox_history TO rm_outbox')
    observe('main-original-name-restored','iam-baseline','domain_event_outbox')
    assert sql("SELECT owner,store_id,writer_epoch,schema_version FROM rm_tx_binding; "
               "SELECT owner,protocol_type,store_id,writer_epoch,route_revision,generation FROM iam_authz_message_protocol;")==binding
    receipt.update(runtime_dml_only=True,actual_business_verified=True,historical_bytes_and_binding_retained=True,
                   both_history_layout_verified=True, each_mixed_layout_verified=True, both_original_names_restored=True)
