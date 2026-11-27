import json
import runpy
import sys
from pathlib import Path
from time import perf_counter

import torch

train_script = Path('src/Athena/train.py')
metrics_file = Path(sys.argv[1])
sys.argv = [str(train_script), *sys.argv[2:]]
sys.path.insert(0, str(train_script.parent.resolve()))

torch.cuda.init()
torch.cuda.reset_peak_memory_stats()
start = perf_counter()
status = 'failed'
try:
    runpy.run_path(str(train_script), run_name='__main__')
    torch.cuda.synchronize()
    status = 'completed'
finally:
    metrics = {
        'status': status,
        'gpu': torch.cuda.get_device_name(),
        'torch_version': torch.__version__,
        'cuda_version': torch.version.cuda,
        'wall_seconds_including_setup_and_checkpoint': round(perf_counter() - start, 3),
        'peak_torch_allocated_mib': round(torch.cuda.max_memory_allocated() / 2**20, 1),
        'peak_torch_reserved_mib': round(torch.cuda.max_memory_reserved() / 2**20, 1),
    }
    metrics_file.write_text(json.dumps(metrics, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(metrics), flush=True)
