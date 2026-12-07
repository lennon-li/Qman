"""Native SDK numeric selection, fixed-runtime priority and version binding."""
from pathlib import Path
import json
import time
from qman import copilot_collector as collector


def test_cli_version_selects_exact_sdk_despite_cache_order(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    for version in ('1.0.96', '1.0.105', '1.0.121', collector.VERSION):
        sdk=tmp_path/f'.cache/copilot/pkg/linux-x64/{version}/copilot-sdk/index.js'
        sdk.parent.mkdir(parents=True, exist_ok=True);sdk.write_text('// synthetic SDK')
    assert collector._find_sdk('1.0.105')==tmp_path/'.cache/copilot/pkg/linux-x64/1.0.105/copilot-sdk/index.js'
    assert collector._find_sdk('1.0.96')==tmp_path/'.cache/copilot/pkg/linux-x64/1.0.96/copilot-sdk/index.js'
    assert collector._find_sdk('1.0.121')==tmp_path/'.cache/copilot/pkg/linux-x64/1.0.121/copilot-sdk/index.js'
    assert set(collector.NATIVE_FLAGS['1.0.121']) == {
        '--no-custom-instructions', '--disable-builtin-mcps',
        '--disable-client-telemetry', '--sync-session=off',
    }
    assert 'process.argv[3]' in collector._PROGRAM


def test_fixed_runtime_has_no_other_cached_sdk_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    older=tmp_path/'.cache/copilot/pkg/linux-x64/1.0.96/copilot-sdk/index.js'
    older.parent.mkdir(parents=True);older.write_text('// synthetic SDK')
    runtime=tmp_path/f'.local/share/qman/copilot/{collector.VERSION}/node_modules/.bin/copilot'
    runtime.parent.mkdir(parents=True);runtime.write_text('synthetic pinned runtime')
    assert collector._find_sdk()!=older
    assert not collector._find_sdk().exists()


def test_nonversion_cache_names_do_not_enter_selection(tmp_path,monkeypatch):
    monkeypatch.setattr(Path,'home',classmethod(lambda cls:tmp_path))
    wrong=tmp_path/'.cache/copilot/pkg/linux-x64/current/copilot-sdk/index.js'
    wrong.parent.mkdir(parents=True);wrong.write_text('// synthetic SDK')
    assert collector._find_sdk()!=wrong


def test_wrapper_path_cannot_shadow_the_collectors_selected_node(tmp_path,monkeypatch):
    monkeypatch.setattr(Path,'home',classmethod(lambda cls:tmp_path))
    sdk=collector._find_sdk();sdk.parent.mkdir(parents=True);sdk.write_text('// synthetic SDK')
    wrapper=tmp_path/'.local/bin/assistant';wrapper.parent.mkdir(parents=True);wrapper.write_text('synthetic wrapper')
    seen=[]
    def which(name,path=None):
        assert name=='node';seen.append(path)
        return '/approved/node' if path is None else '/shadowed/node'
    monkeypatch.setattr(collector.shutil,'which',which)
    monkeypatch.setattr(collector,'_environment',lambda selected:{'PATH':'/shadowed'})
    def capture(argv,environment,timeout,limit=collector.MAX_BYTES):
        if argv[-1]=='--version':return ('GitHub Copilot CLI '+collector.VERSION+'.\n').encode()
        assert argv[0]=='/approved/node'
        return json.dumps({'quotaSnapshots':{'chat':{'entitlementRequests':0,'usedRequests':0,
            'remainingPercentage':100,'isUnlimitedEntitlement':True}},'observedAt':time.time()}).encode()
    monkeypatch.setattr(collector,'_capture',capture)
    assert collector.native_quota()
    assert seen==[None]
