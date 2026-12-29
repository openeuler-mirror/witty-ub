import asyncio
import copy
from contextlib import asynccontextmanager
import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from latency.services import fault_classifier as module
from latency.services.fault_classifier import FaultClassifierService as Service
from latency.routers.diag_case_library import router


def case(case_id='c1',label='Worker故障'):
    return {'id':case_id,'kb_id':'kb-'+case_id,'kb_name':case_id,'report_id':'r-'+case_id,
        'source_fault_id':'F01','source_sidecar_hash':'hash','first_level_label':label,'source_log_ids':[],'label_verified':True}


def sample(item):
    return {'source_id':item['report_id'],'identity':['kb_id:'+item['kb_id']],
        'labels':[item['first_level_label']],'vector':{'mined2:numeric_units:duration':2.},
        'cases':[{'id':item['id'],'source_id':item['report_id'],'label':item['first_level_label']}]}


def test_archive_has_verified_observations_for_every_report():
    from latency.services.report_import import derive_report_id

    rt = module.runtime()
    archive = Path(__file__).resolve().parents[4] / 'data/builtin-reports/builtin-diagnostic-reports.zip'
    entry = json.loads((rt.ASSETS/'manifest.json').read_bytes())['files']['cosine_bank']
    assert entry['archive_sha256'] == hashlib.sha256(archive.read_bytes()).hexdigest()
    bank = rt.asset('cosine_bank', rt.ASSETS)
    observations = {s['report_observation_key']: s for s in bank['sources']}
    assert len(observations) == len(bank['sources']) == entry['reports']
    keys = set()
    with ZipFile(archive) as reports:
        for name in reports.namelist():
            if not name.endswith('.json'):
                continue
            report = json.loads(reports.read(name))
            key = rt.report_observation_key(report)
            assert key not in keys
            keys.add(key)
            report_id, _ = derive_report_id(name, report)
            assert observations[key]['source_id'] == 'report:' + report_id
            assert observations[key]['archive_name'] == Path(name).name
            sample = module.packaged_sample(report, rt, observations)
            assert sample['observation_source'] == 'packaged_report_snapshot'
            assert any(v for k, v in sample['vector'].items() if k.startswith('mined2:numeric_units:'))
    assert keys == observations.keys()


def test_publish_reuses_bundled_weights_only_for_matching_corpus(tmp_path, monkeypatch):
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR', str(tmp_path))
    rt = module.runtime()
    archive = Path(__file__).resolve().parents[4] / 'data/builtin-reports/builtin-diagnostic-reports.zip'
    bank = rt.asset('cosine_bank', rt.ASSETS)
    sources = {source['archive_name']: source for source in bank['sources']}
    managed = {identity for source in sources.values() for identity in source['identity']}
    additions = []
    with ZipFile(archive) as reports:
        for name in reports.namelist():
            if not name.endswith('.json'):
                continue
            report = json.loads(reports.read(name))
            source = sources[Path(name).name]
            labels = sorted({fault['conclusion'].get('component') for fault in report['faults']}
                            & set(rt.COMPONENT_LABELS))
            cases = [{'id': f"{source['source_id']}#{label}", 'label': label,
                      'source_id': source['source_id']} for label in labels]
            additions.append({**source, 'labels': labels, 'cases': cases})

    result = module.train_bundle(list(reversed(additions)), managed, 'original-corpus')
    manifest = rt.model_registry.read_json(result['directory'] / 'manifest.json')
    assert manifest['training_reports'] == 537
    assert manifest['classifier_origin'] == 'bundled'
    assert rt.asset('numeric_classifier', result['directory']) == rt.asset('numeric_classifier', rt.ASSETS)
    assert module.reusable_classifier(rt, additions[1:]) is None
    assert module.reusable_classifier(rt, [{**additions[0], 'log_content_sha256': 'different'}, *additions[1:]]) is None
    assert module.reusable_classifier(rt, [{**additions[0], 'vector': {'different': 1.0}}, *additions[1:]]) is None
    assert module.reusable_classifier(rt, [{**additions[0], 'labels': ['业务故障']}, *additions[1:]]) is None


@pytest.mark.asyncio
async def test_retraining_replaces_cached_seed_features_and_uses_confirmed_label(tmp_path, monkeypatch):
    from latency.services.report_review import ReportReviewService

    rt = module.runtime()
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR', str(tmp_path))
    item = case(label='UDMA故障')
    payload = {'basic_info': {'kb_name': 'example'},
               'faults': [{'id': 'F01', 'conclusion': {'first_level_label': 'UDMA故障'}}]}
    snap = SimpleNamespace(payload=payload, html=tmp_path/'report.html', sidecar_hash='hash')
    monkeypatch.setattr(ReportReviewService, 'require_confirmed', AsyncMock(return_value=snap))
    source = {'report_observation_key': rt.report_observation_key(payload),
              'vector': {'mined2:numeric_units:elapsed': 42}, 'log_content_sha256': 'new-content'}
    observations = {source['report_observation_key']: source}
    def asset(kind, _):
        assert kind == 'cosine_bank'
        return {'sources': [source]}
    monkeypatch.setattr(rt, 'asset', asset)
    key = module.fingerprint({'report': item['report_id'], 'hash': 'hash', 'features': rt.extraction.VERSION})
    (tmp_path/'samples').mkdir()
    with gzip.open(tmp_path/'samples'/(key+'.json.gz'), 'wt') as stream:
        json.dump({'observation_source': 'packaged_verified_snapshot', 'vector': {}}, stream)
    additions, skipped = await Service.samples([item])
    assert not skipped and len(additions) == 1
    assert additions[0]['log_content_sha256'] == 'new-content' and additions[0]['labels'] == ['UDMA故障']
    payload['basic_info']['operation'] = 'SET'
    assert module.packaged_sample(payload, rt, observations) is None
    del payload['basic_info']['operation']
    payload['basic_info']['kb_name'] = 'different-source'
    assert module.packaged_sample(payload, rt, observations) is None


def test_training_input_fingerprint_tracks_packaged_observations(tmp_path, monkeypatch):
    rt = module.runtime()
    monkeypatch.setattr(rt, 'ASSETS', tmp_path)
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR', str(tmp_path/'registry'))
    path = tmp_path/'manifest.json'
    files = {'cosine_bank': {'sha256': 'first'}}
    path.write_text(json.dumps({'files': files}))
    first = module.dataset_fingerprint([case()])
    files['cosine_bank']['sha256'] = 'second'
    path.write_text(json.dumps({'files': files}))
    assert first != module.dataset_fingerprint([case()])


def test_installation_seed_survives_package_updates(tmp_path, monkeypatch):
    rt = module.runtime()
    assets = tmp_path/'package'
    assets.mkdir()
    registry = tmp_path/'registry'
    monkeypatch.setattr(rt, 'ASSETS', assets)
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR', str(registry))
    names = {'numeric_classifier':'model.gz', 'cosine_bank':'bank.gz'}
    manifest = {'files': {kind: {'path': name, 'sha256': 'original'} for kind,name in names.items()}}
    (assets/'manifest.json').write_text(json.dumps(manifest))
    for name in names.values():
        (assets/name).write_bytes(b'original')
    module.preserve_seed_assets(rt)
    assert module.seed_assets(rt) == registry/'seed'
    first = module.dataset_fingerprint([case()])
    manifest['files']['cosine_bank']['sha256'] = 'upgrade'
    (assets/'manifest.json').write_text(json.dumps(manifest))
    (assets/'bank.gz').write_bytes(b'upgrade')
    module.preserve_seed_assets(rt)
    assert module.dataset_fingerprint([case()]) == first
    assert (module.seed_assets(rt)/'bank.gz').read_bytes() == b'original'
    monkeypatch.setenv('WITTY_SYNC_PACKAGED_DATA', '1')
    assert module.seed_assets(rt) == assets
    assert module.dataset_fingerprint([case()]) != first
    assert (registry/'seed'/'bank.gz').read_bytes() == b'original'


@pytest.fixture
def training_env(tmp_path,monkeypatch):
    from latency.services import builtin_reports

    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path));Service._error=None
    cases=[];builds=[];rt=module.runtime()
    async def current():return copy.deepcopy(cases)
    async def samples(items):return [sample(c) for c in items],[]
    def build(additions,managed,digest):
        version='model-'+str(len(builds));directory=tmp_path/'versions'/version;directory.mkdir(parents=True)
        rt.model_registry.atomic_json(directory/'manifest.json',{'dataset_fingerprint':digest})
        builds.append({'additions':additions,'managed':set(managed),'fingerprint':digest})
        return {'version':version,'directory':directory,'sample_count':474+len(additions)}
    monkeypatch.setattr(Service,'cases',current);monkeypatch.setattr(Service,'samples',samples)
    async def worker(*args):return await asyncio.to_thread(module.train_bundle,*args)
    monkeypatch.setattr(module,'build_in_process',worker)
    monkeypatch.setattr(module,'train_bundle',build)
    monkeypatch.setattr(builtin_reports,'import_in_progress',AsyncMock(return_value=False))
    return SimpleNamespace(cases=cases,builds=builds,build=build,rt=rt,root=tmp_path)


@pytest.mark.asyncio
async def test_confirmed_add_and_delete_retrain_and_preserve_withdrawn_seed_identity(training_env):
    env=training_env
    await Service.reconcile();assert (await Service.status())['status']=='idle'
    env.cases.append(case());assert (await Service.status())['status']=='pending'
    await Service.reconcile();state=await Service.status()
    assert state['status']=='ready' and state['sample_count']==475
    env.cases.clear();assert (await Service.status())['status']=='pending'
    await Service.reconcile()
    assert len(env.builds)==2 and env.builds[1]['additions']==[]
    assert 'kb_id:kb-c1' in env.builds[1]['managed']
    assert (await Service.status())['model_version']=='model-1'
    await Service.reconcile();assert len(env.builds)==2


@pytest.mark.asyncio
async def test_classifier_upgrade_retains_active_model_until_confirmed_cases_change(training_env, monkeypatch):
    env = training_env
    env.cases.append(case())
    with monkeypatch.context() as patch:
        patch.setattr(module, 'CLASSIFIER_VIEW', 'numeric_units')
        patch.setattr(module, 'CLASSIFIER_CONFIG', {**module.CLASSIFIER_CONFIG, 'C': 1.0})
        await Service.reconcile()
    assert (await Service.status())['status'] == 'ready'
    await Service.reconcile()
    assert len(env.builds) == 1
    assert (await Service.status())['model_version'] == 'model-0'
    env.cases.append(case('added'))
    assert (await Service.status())['status'] == 'pending'
    await Service.reconcile()
    assert (await Service.status())['model_version'] == 'model-1'
    assert len(env.builds[1]['additions']) == 2


@pytest.mark.asyncio
async def test_failed_container_import_overrides_ready_notice_until_recovered(training_env, monkeypatch):
    env = training_env
    env.cases.append(case())
    monkeypatch.setenv('WITTY_SYNC_PACKAGED_DATA', '1')
    monkeypatch.setenv('WITTY_DIR', str(env.root))
    await Service.reconcile()
    path = env.root / '.builtin-reports-status'
    path.write_text('importing\n')
    assert (await Service.status())['status'] == 'importing'
    path.write_text('failed 内置报告同步失败，请检查 builtin_report_import.log\n')
    state = await Service.status()
    assert state['status'] == 'import_failed' and 'builtin_report_import.log' in state['message']
    with monkeypatch.context() as patch:
        patch.setattr(Service, 'lease', lambda: pytest.fail('partial data must not be trained'))
        await Service.tick()
    path.write_text('ready\n')
    assert (await Service.status())['status'] == 'ready'


@pytest.mark.asyncio
async def test_container_refreshes_changed_baseline_once(training_env, monkeypatch):
    env = training_env
    env.cases.append(case())
    await Service.reconcile()
    monkeypatch.setenv('WITTY_SYNC_PACKAGED_DATA', '1')
    monkeypatch.setenv('WITTY_DIR', str(env.root))
    (env.root / '.builtin-reports-status').write_text('ready\n')
    monkeypatch.setattr(module, 'dataset_fingerprint', lambda cases: 'new-package')
    assert (await Service.status())['status'] == 'pending'
    await Service.reconcile()
    await Service.reconcile()
    assert len(env.builds) == 2
    assert env.builds[-1]['fingerprint'] == 'new-package'
    assert (await Service.status())['status'] == 'ready'


@pytest.mark.asyncio
async def test_existing_unweighted_version_migrates_once(training_env, monkeypatch):
    env = training_env
    env.cases.append(case())
    with monkeypatch.context() as patch:
        patch.setattr(module.runtime().family_training, 'WEIGHTS', {})
        await Service.reconcile()
    await Service.reconcile()
    await Service.reconcile()
    assert len(env.builds) == 2
    active = module.runtime().model_registry.active_directory()
    assert json.loads((active/'manifest.json').read_bytes())['family_weights'] == {
        'all_context': 0.5, 'templates': 1.0, 'sequences': 0.5}
    assert (env.root/'versions/model-0').is_dir()


@pytest.mark.asyncio
async def test_changes_during_training_discard_stale_bundle_and_restart_immediately(training_env,monkeypatch):
    env=training_env;env.cases.append(case())
    def changing(*args):
        result=env.build(*args)
        if len(env.builds)==1:env.cases.append(case('c2'))
        return result
    monkeypatch.setattr(module,'train_bundle',changing)
    await Service.reconcile()
    assert (await Service.status())['status']=='ready'
    assert not (env.root/'versions/model-0').exists()
    assert len(env.builds)==2 and len(env.builds[-1]['additions'])==2


@pytest.mark.asyncio
async def test_running_work_is_cancelled_before_restarting_latest_snapshot(training_env,monkeypatch):
    env=training_env;env.cases.append(case());started=asyncio.Event();cancelled=asyncio.Event();calls=0
    async def worker(*args):
        nonlocal calls
        calls+=1
        if calls==1:
            started.set()
            try:await asyncio.Future()
            finally:cancelled.set()
        assert cancelled.is_set()
        return env.build(*args)
    monkeypatch.setattr(module,'build_in_process',worker)
    monkeypatch.setattr(module,'CHANGE_CHECK_SECONDS',.01)
    task=asyncio.create_task(Service.reconcile());await started.wait()
    env.cases.clear();env.cases.append(case('replacement'))
    await asyncio.wait_for(task,5)
    assert calls==2 and cancelled.is_set()
    assert env.builds[-1]['additions'][0]['source_id']=='r-replacement'
    assert (await Service.status())['status']=='ready'


@pytest.mark.asyncio
async def test_failed_training_keeps_old_active_model_and_can_retry(training_env,monkeypatch):
    env=training_env;env.cases.append(case());await Service.reconcile()
    active=(env.root/'active.json').read_bytes();env.cases.append(case('c2'))
    def fail(*args):raise ValueError('训练样本不完整')
    monkeypatch.setattr(module,'train_bundle',fail);await Service.reconcile()
    assert (await Service.status())['status']=='failed'
    assert (env.root/'active.json').read_bytes()==active
    await Service.retry();monkeypatch.setattr(module,'train_bundle',env.build)
    await Service.reconcile();assert (await Service.status())['status']=='ready'
    assert (env.root/'active.json').read_bytes()!=active


@pytest.mark.asyncio
async def test_unacquired_database_lease_does_not_start_training(monkeypatch):
    @asynccontextmanager
    async def lease():yield False
    reconcile=AsyncMock();monkeypatch.setattr(Service,'lease',lease);monkeypatch.setattr(Service,'reconcile',reconcile)
    await Service.tick();reconcile.assert_not_awaited()


@pytest.mark.asyncio
async def test_interrupted_initial_import_defers_training(monkeypatch):
    from latency.services import builtin_reports

    @asynccontextmanager
    async def lease():
        yield True

    monkeypatch.setattr(Service, 'lease', lease)
    monkeypatch.setattr(builtin_reports, 'bootstrap_incomplete', AsyncMock(return_value=True))
    reconcile = AsyncMock()
    monkeypatch.setattr(Service, 'reconcile', reconcile)
    await Service.tick()
    reconcile.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_changes_are_visible_while_training(training_env):
    env=training_env
    Service._write({'status':'training','attempt_fingerprint':module.fingerprint([])})
    env.cases.append(case())
    state=await Service.status();assert state['pending_changes'] and state['status']=='training'
    assert '当前模型可继续用于生成定界报告' in state['message']


@pytest.mark.asyncio
async def test_import_in_progress_is_reported_instead_of_pending(training_env,monkeypatch):
    from latency.services import builtin_reports

    training_env.cases.append(case())
    assert (await Service.status())['status']=='pending'
    monkeypatch.setattr(builtin_reports,'import_in_progress',AsyncMock(return_value=True))
    state = await Service.status()
    assert state['status']=='importing' and not state['pending_changes']
    assert '可使用当前模型生成定界报告' in state['message']


@pytest.mark.asyncio
async def test_ready_status_reports_existing_bundled_model(training_env,monkeypatch):
    env = training_env
    env.cases.append(case())

    def bundled(*args):
        result = env.build(*args)
        path = result['directory']/'manifest.json'
        env.rt.model_registry.atomic_json(path, {**json.loads(path.read_text()), 'classifier_origin':'bundled'})
        return result

    monkeypatch.setattr(module,'train_bundle',bundled)
    await Service.reconcile()
    state = await Service.status()
    assert state['status']=='ready' and state['classifier_origin']=='bundled'
    assert '已复用内置故障分类器' in state['message']
    previous = Service._read()
    previous.pop('classifier_origin')
    Service._write(previous)
    assert (await Service.status())['classifier_origin']=='bundled'


def test_status_route_and_authenticated_manual_retry(monkeypatch):
    result={'status':'training','message':'故障分类器训练中','confirmed_case_count':3}
    monkeypatch.setattr(Service,'status',AsyncMock(return_value=result));retry=AsyncMock(return_value=result)
    monkeypatch.setattr(Service,'retry',retry)
    app=FastAPI();app.include_router(router);client=TestClient(app)
    assert client.get('/diag_case_library/classifier/status').json()['result']['status']=='training'
    response=client.post('/diag_case_library/classifier/retrain',json={'requested_by':'ops'})
    assert response.status_code==200;retry.assert_awaited_once()


def test_real_bundle_fit_can_export_binary_model_with_all_context(tmp_path,monkeypatch):
    rt=module.runtime();monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    seed={'sources':[{'source_id':f'seed-{i}','identity':[f'kb_id:{i}'],
          'vector':{'mined2:numeric_units:x':float(i+1),'query:legacy:other':100.}} for i in range(20)],
          'cases':[{'id':str(i),'source_id':f'seed-{i}','label':'Worker故障' if i<10 else '硬件故障'} for i in range(20)]}
    monkeypatch.setattr(rt,'asset',lambda *args:seed)
    result=module.train_bundle([],set(),'snapshot')
    with gzip.open(result['directory']/'numeric_classifier.json.gz','rt') as stream:model=json.load(stream)
    assert model['view']=='all_context_v2'
    assert model['metadata']['config']['C']==0.1
    assert set(model['feature_names'])=={'mined2:numeric_units:x','query:legacy:other'}
    assert model['metadata']['dataset_fingerprint']=='snapshot'
    rt.validate_model(model)
    assert len(model['classes'])==2 and len(model['coefficients'])==1


def test_runtime_loads_new_versions_and_pins_model_and_bank(tmp_path,monkeypatch):
    import hashlib
    rt=module.runtime();monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    classes=list(rt.feature_vectors.LABELS);key='mined2:numeric_units:signal'
    for version,winner in [('first','硬件故障'),('second','Worker故障')]:
        directory=tmp_path/'versions'/version;directory.mkdir(parents=True)
        model={'schema_version':'label-reranker-v1','kind':'logistic','view':'numeric_units','feature_names':[key],
            'classes':classes,'coefficients':[[0.] for _ in classes],
            'intercept':[10. if label==winner else 0. for label in classes],
            'metadata':{'model_id':version,'feature_version':rt.extraction.VERSION}}
        bank={'schema_version':rt.cosine_matching.VERSION,'sources':[],'cases':[]};files={}
        for kind,value in [('numeric_classifier',model),('cosine_bank',bank)]:
            path=directory/(kind+'.json.gz')
            with gzip.open(path,'wt') as stream:json.dump(value,stream)
            files[kind]={'path':path.name,'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
        rt.model_registry.atomic_json(directory/'manifest.json',{'files':files})
    profile={'schema_version':'legacy-evidence-v1','status_codes':[],'failure_mode_ids':[],
        'latency_components':[],'operation':'GET','log_semantic_profile':{}}
    context=rt.unknown_context();context['families']['numeric_units']={'signal':1.}
    rt.model_registry.atomic_json(tmp_path/'active.json',{'version':'first'})
    original=rt.asset;seen=[]
    def swapping(kind,assets_dir=None):
        seen.append(Path(assets_dir).name)
        value=original(kind,assets_dir)
        if kind=='cosine_bank':rt.model_registry.atomic_json(tmp_path/'active.json',{'version':'second'})
        return value
    monkeypatch.setattr(rt,'asset',swapping)
    assert rt.match(profile,context=context)['decision']['label']=='硬件故障'
    assert seen==['first','first']
    assert rt.match(profile,context=context)['decision']['label']=='Worker故障'


@pytest.mark.parametrize('labels,reason',[
    ([], '独立来源 0 个'),
    (['Worker故障']*20,'至少需要两类'),
    (['Worker故障']*19+['硬件故障'],'两类各有 5 个独立来源'),
    (['Worker故障']*5+['硬件故障']*5,'至少需要 20 个'),
])
def test_insufficient_corpus_exports_only_current_k4_not_old_classifier(tmp_path,monkeypatch,labels,reason):
    rt=module.runtime();monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    seed={'sources':[{'source_id':str(i),'identity':[],
          'vector':{'mined2:numeric_units:x':i+1}} for i in range(len(labels))],
          'cases':[{'id':str(i),'source_id':str(i),'label':label} for i,label in enumerate(labels)]}
    monkeypatch.setattr(rt,'asset',lambda *args:seed)
    result=module.train_bundle([],set(),'small')
    manifest=json.loads((result['directory']/'manifest.json').read_text())
    assert reason in manifest['classifier_disabled_reason']
    assert set(manifest['files'])=={'cosine_bank'}
    assert not (result['directory']/'numeric_classifier.json.gz').exists()
    with gzip.open(result['directory']/'cosine_bank.json.gz','rt') as stream:bank=json.load(stream)
    assert len(bank['sources'])==len(labels)


@pytest.mark.asyncio
async def test_deleting_all_managed_seed_sources_replaces_active_with_empty_k4(tmp_path,monkeypatch):
    rt=module.runtime();monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    seed=rt.asset('cosine_bank',rt.ASSETS)
    managed={i for s in seed['sources'] for i in s.get('identity',[])}
    result=module.train_bundle([],managed,'deleted')
    assert result['sample_count']==0 and result['training_reason']
    rt.model_registry.atomic_json(tmp_path/'active.json',{'version':result['version']})
    profile={'schema_version':'legacy-evidence-v1','status_codes':[],'failure_mode_ids':[],
        'latency_components':[],'operation':'GET','log_semantic_profile':{}}
    context=rt.unknown_context();context['families']['numeric_units']={'duration':1.}
    matching=rt.match(profile,context=context)
    assert matching['decision']['label'] is None
    assert matching['fallback_used'] and 'insufficient_training_data' in matching['decision']['fallback_reason']
    assert matching['candidates']==[]


@pytest.mark.asyncio
async def test_subprocess_cancellation_terminates_cpu_worker_and_cleans_output(tmp_path,monkeypatch):
    import sys
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    original=asyncio.create_subprocess_exec;started=asyncio.Event();children=[]
    async def slow_child(*args,**kwargs):
        child=await original(sys.executable,'-c','import time; time.sleep(60)',**kwargs)
        children.append(child);started.set();return child
    monkeypatch.setattr(asyncio,'create_subprocess_exec',slow_child)
    task=asyncio.create_task(module.build_in_process([],set(),'cancel'))
    await started.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert children[0].returncode is not None
    assert not list((tmp_path/'jobs').iterdir())


@pytest.mark.asyncio
async def test_real_subprocess_fits_portable_bundle_in_isolated_registry(tmp_path,monkeypatch):
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    result=await asyncio.wait_for(module.build_in_process([],set(),'process-test'),60)
    rt=module.runtime()
    manifest=rt.model_registry.read_json(result['directory']/'manifest.json')
    assert manifest['training_reports']>400 and manifest['dataset_fingerprint']=='process-test'
    assert 'numeric_classifier' in manifest['files']
    assert not (tmp_path/'active.json').exists()
    assert not list((tmp_path/'jobs').iterdir())


@pytest.mark.asyncio
async def test_missing_verification_is_skipped_before_reading_observation(tmp_path,monkeypatch):
    from latency.services.report_review import ReportReviewService
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    require=AsyncMock();monkeypatch.setattr(ReportReviewService,'require_confirmed',require)
    item=case();item['label_verified']=False
    samples,skipped=await Service.samples([item])
    assert samples==[] and len(skipped)==1 and '未完成检验' in skipped[0]['reason']
    require.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_label', [None, '', '  '])
async def test_multifault_report_keeps_labeled_case(tmp_path, monkeypatch, missing_label):
    from latency.services.report_review import ReportReviewService

    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR', str(tmp_path))
    f01 = case(label='硬件故障')
    f02 = {**f01, 'id': 'c2', 'source_fault_id': 'F02', 'first_level_label': missing_label}
    payload = {'faults': [{'id': 'F01', 'conclusion': {'first_level_label': '硬件故障'}},
                          {'id': 'F02', 'conclusion': {'first_level_label': missing_label}}]}
    snapshot = SimpleNamespace(payload=payload, sidecar_hash='hash')
    monkeypatch.setattr(ReportReviewService, 'require_confirmed', AsyncMock(return_value=snapshot))
    monkeypatch.setattr(module, 'sidecar_sample', lambda *_: {
        'identity': ['kb_id:kb-c1'], 'vector': {'mined2:numeric_units:duration': 2}})

    samples, skipped = await Service.samples([f02, f01])
    assert skipped == [{'case_id': 'c2', 'reason': '一级标签缺失'}]
    assert len(samples) == 1 and samples[0]['labels'] == ['硬件故障']
    assert [(c['id'], c['source_fault_id']) for c in samples[0]['cases']] == [('c1', 'F01')]

    # A labeled fault in the confirmed snapshot still needs a matching confirmed case.
    payload['faults'][1]['conclusion']['first_level_label'] = 'UDMA故障'
    samples, skipped = await Service.samples([f02, f01])
    assert not samples
    assert skipped == [{'case_id': 'c2', 'reason': '一级标签缺失'},
                       {'case_id': 'c1', 'reason': '多故障报告尚未全部确认'}]


@pytest.mark.asyncio
async def test_incomplete_multifault_report_cannot_be_used_as_global_training_row(tmp_path,monkeypatch):
    from latency.services.report_review import ReportReviewService
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR',str(tmp_path))
    payload={'faults':[{'id':'F01','conclusion':{'first_level_label':'Worker故障'}},
                       {'id':'F02','conclusion':{'first_level_label':'硬件故障'}}]}
    monkeypatch.setattr(ReportReviewService,'require_confirmed',AsyncMock(return_value=SimpleNamespace(payload=payload)))
    samples,skipped=await Service.samples([case()])
    assert samples==[] and len(skipped)==1 and '尚未全部确认' in skipped[0]['reason']


@pytest.mark.asyncio
async def test_insufficient_state_recovers_after_data_is_replenished(training_env,monkeypatch):
    env=training_env;env.cases.append(case())
    def small(*args):
        result=env.build(*args);result.update(training_reason='至少需要 20 个来源',class_counts={'Worker故障':1})
        return result
    monkeypatch.setattr(module,'train_bundle',small);await Service.reconcile()
    state=await Service.status();assert state['status']=='insufficient_data' and state['training_reason']
    await Service.reconcile();assert len(env.builds)==1
    env.cases.append(case('c2','硬件故障'))
    monkeypatch.setattr(module,'train_bundle',env.build);await Service.reconcile()
    assert (await Service.status())['status']=='ready'


@pytest.mark.asyncio
async def test_crash_after_publication_recovers_status_without_retraining(training_env):
    env=training_env;env.cases.append(case());await Service.reconcile()
    state=Service._read();state.update(status='training',trained_fingerprint=None);Service._write(state)
    await Service.reconcile()
    assert (await Service.status())['status']=='ready' and len(env.builds)==1


@pytest.mark.asyncio
async def test_all_dictionary_components_reach_training_and_k4(tmp_path, monkeypatch):
    from latency.services.label_taxonomy import load_taxonomy
    from latency.services.report_review import ReportReviewService

    rt = module.runtime()
    labels = rt.COMPONENT_LABELS
    taxonomy = load_taxonomy()
    assert set(labels) == set(taxonomy.first_levels)
    monkeypatch.setenv('WITTY_CLASSIFIER_MODEL_DIR', str(tmp_path))
    seed = {'sources': [], 'cases': []}
    cases = []
    snapshots = {}
    vectors = {}
    for index, label in enumerate(labels):
        signal = f'mined2:numeric_units:measurement_{index}'
        # A small class can participate alongside established classes.
        for replica in range(3 if label == 'UDMA故障' else 5):
            item = case(f'{index}-{replica}', label)
            cases.append(item)
            fault = {'id': 'F01', 'conclusion': {'first_level_label': label,
                                                  'second_level_label': sorted(taxonomy.pairs[label])[0]}}
            snapshots[item['report_id']] = SimpleNamespace(payload={'faults': [fault]}, sidecar_hash='hash', report_id=item['report_id'])
            vectors[item['report_id']] = {
                'vector': {signal: 1.0, f'mined2:templates:pattern_{index}': 1.0},
                'identity': [item['id']], 'log_content_sha256': item['id'],
            }

    async def snapshot(report_id, expected_hash):
        return snapshots[report_id]

    monkeypatch.setattr(ReportReviewService, 'require_confirmed', snapshot)
    monkeypatch.setattr(module, 'sidecar_sample', lambda snap, _: vectors[snap.report_id])
    additions, skipped = await Service.samples(cases)
    assert len(additions) == len(cases) and not skipped
    with monkeypatch.context() as patch:
        patch.setattr(rt, 'asset', lambda *args: seed)
        result = module.train_bundle(additions, set(), 'all-components')
    directory = result['directory']
    model = rt.asset('numeric_classifier', directory)
    assert set(model['classes']) == set(labels)
    profile = {'schema_version': 'legacy-evidence-v1', 'status_codes': [], 'failure_mode_ids': [],
               'latency_components': [], 'operation': None, 'log_semantic_profile': {}}
    for index, label in enumerate(labels):
        context = rt.unknown_context()
        context['families']['numeric_units'] = {f'measurement_{index}': 1.0}
        context['families']['templates'] = {f'pattern_{index}': 1.0}
        result = rt.match(profile, context=context, assets_dir=directory)
        assert (result['decision']['method'], result['decision']['label']) == ('all_context_classifier', label)
        assert result['retrieval_decision']['label'] == label
        assert rt.match(profile, context=context, assets_dir=directory, allow_classifier=False)['decision']['label'] == label
