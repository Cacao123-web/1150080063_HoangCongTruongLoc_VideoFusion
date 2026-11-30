"""Download official pretrained weights once; inference remains on this computer."""
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from dotenv import load_dotenv
ROOT=Path(__file__).resolve().parent
load_dotenv(ROOT/'.env')

def main():
    from huggingface_hub import snapshot_download, hf_hub_download
    from local_ai import VISION_MODEL, TEXT_MODEL
    import os
    ollama=shutil.which('ollama')
    if not ollama:
        raise RuntimeError('Install Ollama from https://ollama.com/download/windows then reopen Terminal.')
    try:
        urllib.request.urlopen('http://127.0.0.1:11434/api/tags',timeout=5).close()
    except Exception as exc:
        raise RuntimeError('Start the Ollama application, then run this script again.') from exc
    print('1/4 Downloading speech recognition model...',flush=True)
    from faster_whisper import WhisperModel
    model=WhisperModel(os.getenv('VF_WHISPER_MODEL','base'),device='cpu',compute_type='int8')
    del model
    print('2/4 Downloading visual model...',flush=True)
    snapshot_download(VISION_MODEL, local_dir=ROOT/'models'/'smolvlm2',
        allow_patterns=['*.json','*.safetensors','*.txt','*.model','README.md','LICENSE*'])
    print('3/4 Downloading text model...',flush=True)
    subprocess.run([ollama,'pull',os.getenv('VF_TEXT_MODEL',TEXT_MODEL)],check=True)
    print('4/4 Downloading Vietnamese and English voices...',flush=True)
    voices=ROOT/'models'/'voices'; voices.mkdir(parents=True,exist_ok=True)
    for lang,locale,name in [('vi','vi_VN','vais1000'),('en','en_US','lessac')]:
        prefix=f'{lang}/{locale}/{name}/medium'
        voice=f'{locale}-{name}-medium'
        for filename in (voice+'.onnx',voice+'.onnx.json','MODEL_CARD'):
            source=hf_hub_download('rhasspy/piper-voices',f'{prefix}/{filename}')
            shutil.copy2(source,voices/(voice+'-MODEL_CARD.txt' if filename=='MODEL_CARD' else filename))
    from local_ai import check_ready
    check_ready(True)
    print('AI models ready. Run 03_START_WINDOWS.bat. No API key is needed.')

if __name__=='__main__':
    try: main()
    except Exception as exc:
        print('SETUP FAILED:',exc,file=sys.stderr)
        sys.exit(1)
