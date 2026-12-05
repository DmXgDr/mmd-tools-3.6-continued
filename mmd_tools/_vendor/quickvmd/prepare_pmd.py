"""Convert a private PMD input with the same MMD Tools used by Blender."""
import sys
from pathlib import Path

# This isolated worker needs only the add-on's PMD/PMX codecs.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.pmd.importer import import_pmd_to_pmx
from core import pmx

source, target = sys.argv[-2:]
model = import_pmd_to_pmx(source)
model.name = model.name_e = 'MMDTools'
model.comment = model.comment_e = ''
pmx.save(target, model)
