#!/usr/bin/env python3
"""Validate a local memory encoder or prepare a pinned encoder snapshot."""
import argparse
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.retrieval.config import load_local_memory_config
from backend.retrieval.embedding import write_artifact_manifest, artifact_digest
from scripts.path_utils import resolve_path


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=root / 'config/config-local-memory.yaml')
    args = parser.parse_args()
    config = load_local_memory_config(args.config.expanduser(), root).embedding
    if config.model_id is None:
        from backend.retrieval.embedding import LocalEmbeddingEncoder

        encoder = LocalEmbeddingEncoder(config, root)
        vector = encoder.encode_query('Local memory retrieval check.')
        print(f'Local encoder validated ({len(vector)} dimensions).')
        return

    path = resolve_path(config.local_model_path, root)
    if (path / 'artifact-manifest.json').exists():
        artifact_digest(path, model_id=config.model_id, revision=config.revision)
        print('Local encoder artifact already validated.')
        return
    from huggingface_hub import snapshot_download
    from backend.utils.terminal_progress import make_unified_tqdm_class
    snapshot_download(repo_id=config.model_id, revision=config.revision, local_dir=path,
                      allow_patterns=['*.json', '*.safetensors', '*.txt', '*.model', '*.bin'],
                      ignore_patterns=['onnx/*', 'openvino/*', 'pytorch_model.bin'],
                      tqdm_class=make_unified_tqdm_class(scope='本地记忆', context='下载模型'))
    write_artifact_manifest(path, model_id=config.model_id, revision=config.revision)
    print('Prepared pinned local encoder and artifact checksums.')


if __name__ == '__main__':
    main()
