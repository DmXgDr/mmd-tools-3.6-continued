"""Run with Python 3.10+: python tools/test_preset_catalog.py"""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

class CatalogTest(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        util=SimpleNamespace(user_resource=lambda k:str(self.root/k),preset_paths=lambda k:[],
                             is_path_builtin=lambda p:False)
        with patch.dict(sys.modules,{'bpy':SimpleNamespace(utils=util)}):
            spec=importlib.util.spec_from_file_location('catalog',Path(__file__).resolve().parents[1]/'mmd_tools/preset_store.py')
            self.lib=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.lib)
        self.addCleanup(self.lib.close)
        self.g=self.lib.GENERAL
    def old(self,op,n,body):
        p=self.root/'SCRIPTS/presets/operator'/op/(n+'.py')
        p.parent.mkdir(exist_ok=True,parents=True);p.write_text(body,'utf8');return p
    def test_conflicts_orphans_and_deletion(self):
        g=self.g;l=self.lib
        keep=self.old(g,'520','op.margin=50')
        alias=self.old('mmd_tools_drop.import_vmd','520','op.margin=63')
        unique=self.old('mmd_tools_drop.import_vmd','OLD','op.margin=84')
        backup=self.root/'CONFIG/mmd_tools_public/default_operator_presets.json'
        backup.parent.mkdir(parents=True);backup.write_text(json.dumps({g:{'name':'520','code':'op.margin=17'},g+'@60':{'name':'520','code':'op.margin=100'}}),'utf8')
        self.assertEqual([n for _,n in l.rows(g)],['520'])
        ident=l.default_id(g);self.assertEqual(l.default_id(g+'@60'),ident)
        self.assertEqual(l.entry(g,ident)[1]['margin'],50)
        self.assertFalse(alias.exists());self.assertTrue(unique.exists())
        other=l.add('mmd_tools.export_vmd','520',{'scale':2})
        l.remove(g,ident);self.assertFalse(keep.exists())
        self.assertEqual(l.default_id(g+'@60'),0);self.assertFalse(json.loads(backup.read_text()))
        late=self.old('mmd_tools_drop.import_vmd','520','op.margin=1')
        l.close();self.assertEqual(l.rows(g),[]);self.assertFalse(late.exists())
        self.assertEqual(l.recover(),1);self.assertEqual([(n) for _,n in l.rows(g)],['OLD'])
        self.assertTrue(unique.exists());self.assertEqual(l.entry('mmd_tools.export_vmd',other)[0],'520')
    def test_upgrade_from_shared_catalog(self):
        l=self.lib;g=l.GENERAL;c=l.CAMERA
        both=l.add(g,'同名',{'margin':7})
        l.add(g,'只在角色用',{'bridge_bake':True})
        gone=l.add(g,'删掉的',{'margin':1});l.remove(g,gone)
        cx=l.connection()
        with cx:
            cx.execute('insert into defaults values(?,?)',(c,both))
            cx.execute('insert into defaults values(?,?)',(g,both))
            cx.execute('pragma user_version=2')
        l.close()
        self.old(c,'同名','op.margin=31')
        self.old(c,'删掉的','op.margin=100')
        camera=l.default_id(c)
        self.assertNotEqual(both,camera)
        self.assertEqual(l.entry(c,camera),('同名',{'margin':31}))
        self.assertEqual(l.entry(g,both),('同名',{'margin':7}))
        self.assertEqual([n for _,n in l.rows(c)],['同名'])
        l.remove(c,camera);l.close();l.recover()
        self.assertEqual(l.rows(c),[])
        self.assertEqual(l.default_id(g),both)
        self.assertEqual(l.default_id(c),0)

    def test_stable_ids_and_literal_import(self):
        l=self.lib;g=self.g;i=l.add(g,'中文 520',{'margin':50})
        l.add(g,'000',{'scale':2});self.assertIn(('中文 520','中文 520','使用此预设',i+1),l.items(g,True))
        with self.assertRaises(ValueError):l.add(g,'中文 520',{})
        l.close();self.assertEqual(l.entry(g,i),('中文 520',{'margin':50}))
        self.assertEqual(l.literal_assignments("op.margin = ignored()\nop.scale=0.15"),{'scale':0.15})
        self.assertEqual(l.literal_assignments("op.types={'B','A'}\nop.vec=(0,1)"),{'types':['A','B'],'vec':[0,1]})

if __name__=='__main__':main()
