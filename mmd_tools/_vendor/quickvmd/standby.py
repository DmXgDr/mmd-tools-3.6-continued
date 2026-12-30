"""One predicted PMX, one fresh private worker. No listener, cross-project pool or persistent settings."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

class Standby:
    def __init__(self):
        self.slot = None

    def close(self):
        slot, self.slot = self.slot, None
        if slot:
            proc, root, _ = slot
            try:
                proc.stdin.close()   # anonymous pipe EOF retires this unused instance
            except OSError:
                pass
            if proc.poll() is not None:
                shutil.rmtree(root, ignore_errors=True)

    def preview(self, python, model):
        """Single-use initial PMX load, only during an opted-in VMD import.
        No motion file is opened here. A real request still hashes both models.
        No input polling on Blender's main thread and no process after pipe EOF.
        """
        if self.slot:
            return None
        root=None
        try:
            worker=Path(__file__).with_name('worker.py')
            if not python.is_file() or not model.is_file() or not worker.with_name('runtime.zip').is_file():
                return None
            root=Path(tempfile.mkdtemp(prefix='mmdtools-next-'))
            cmd=[str(python),'-I','-B','-X','utf8',str(worker),'--first',str(root),str(os.getpid()),str(model)]
            proc=subprocess.Popen(cmd,cwd=worker.parent,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,
                                  stderr=subprocess.STDOUT,bufsize=0,creationflags=subprocess.CREATE_NO_WINDOW)
            self.slot=proc,root,time.monotonic()
            return proc
        except (OSError,ValueError,subprocess.SubprocessError):
            if root:shutil.rmtree(root,ignore_errors=True)
            return None

    @staticmethod
    def _likely_hit(request):
        # Scheduling hint only. Never authorize publication here. The worker
        # rechecks every input, model, option and the stored output digest.
        if not request or request.get('edit') or not request.get('file_import'):
            return False
        prior=request.get('previous_bake')
        if not isinstance(prior,dict):
            return False
        try:
            key=prior.get('key',[])
            if not isinstance(key,list) or len(key)<8 or key[0]!='stable-avi-v1':
                return False
            if request.get('input_digest') and request['input_digest'] not in key:
                return False
            index=5 if key[1]=='display-track-v1' else 4
            if key[index:index+4]!=[request.get('source_rate',30),request['rate'],request['preroll'],request['tail']]:
                return False
            return Path(request.get('input') or request['motion']).stat().st_size==prior.get('input_size')
        except (OSError,KeyError,ValueError,TypeError):
            return False

    def start(self, python, worker, folder, request=None):
        """Submit a job once. Admission never equates a same-name PMX with the same model."""
        slot = self.slot
        # Do not wait for a model preloader to finish just to copy a cached VMD.
        # If the hint is wrong the independent worker performs a real cold bake.
        if slot and self._likely_hit(request) and '--first' in slot[0].args:
            self.close()
            slot=None
        if slot and not self._likely_hit(request):
            proc, root, started = slot
            address = str(folder).encode('utf-8') + b'\n'
            if (proc.poll() is None and time.monotonic() - started < 52
                    and len(address) < 3072 and folder.parent==root.parent):
                try:
                    # One bounded write, no blocking read on Blender's main thread.
                    if proc.stdin.write(address) == len(address):
                        self.slot = None
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                        proc._bridge_root = root
                        return proc
                except (BrokenPipeError, OSError):
                    pass
            self.close()
        with (folder/'worker.log').open('wb') as log:
            return subprocess.Popen([str(python),'-I','-B','-X','utf8',str(worker),str(folder)],
                                    cwd=folder,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                                    creationflags=subprocess.CREATE_NO_WINDOW)

    def finished(self, proc, folder, success):
        """Runs only after the claimed process has exited, immediately before job cleanup."""
        old = getattr(proc,'_bridge_root',None)
        if old:
            shutil.rmtree(old,ignore_errors=True)
        # The speculative job may already be working while Blender is
        # importing the VMD. Only retire our own prediction on worker failure.
        child = getattr(proc, '_bridge_prediction', None)
        if child is not None:
            if not success and self.slot and self.slot[0] is child:
                self.close()
            return
        if success:
            self.prepare_next(proc, folder)

    def prepare_next(self, proc, folder):
        """Called on the UI thread only after a verified result has been published.
        The worker atomically renames next.partial to next.pmx and never reads
        that file again. If it isn't ready yet, finished() will try later.
        """
        if getattr(proc, '_bridge_prediction', None) is not None:
            return
        source = folder/'next.pmx'
        if not source.is_file() or (folder/'cancel').exists() or (folder/'abandoned').exists():
            return
        root = None
        try:
            self.close()
            # Use the same private temporary volume. Move only the worker's dedicated
            # physics-only copy; never rename or copy the original user's PMX here.
            root = Path(tempfile.mkdtemp(dir=str(folder.parent),prefix='mmdtools-next-'))
            source.replace(root/'physics.pmx')
            worker = Path(__file__).with_name('worker.py')
            python = proc.args[0]
            cmd = [str(python),'-I','-B','-X','utf8',str(worker),'--next',str(root),str(os.getpid()),
                   '1' if (folder/'compat').exists() else '0']
            child = subprocess.Popen(cmd,cwd=worker.parent,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,
                                     stderr=subprocess.STDOUT,bufsize=0,creationflags=subprocess.CREATE_NO_WINDOW)
            self.slot = child,root,time.monotonic()
            proc._bridge_prediction = child
        except (OSError,ValueError,subprocess.SubprocessError):
            if root:
                shutil.rmtree(root,ignore_errors=True)
            # Speculation is optional. A successfully exported VMD always stays valid.
