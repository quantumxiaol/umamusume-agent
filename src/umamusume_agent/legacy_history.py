"""Restore an operator-verified user's legacy JSONL files into their private history."""
import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID


PRIVATE_HISTORY = 'owners-v1'
RESTORED_DIALOGUES = 'restored-legacy-dialogues'
RESTORED_SCENES = 'restored-legacy-scenes'


def _copy_records(source: Path, target: Path, old_owner: str, owner: str) -> None:
    with source.open(encoding='utf-8', newline='') as reader, target.open('x', encoding='utf-8', newline='') as writer:
        for number, line in enumerate(reader, 1):
            if not line.strip():
                writer.write(line)
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                if source.name == 'history.jsonl':
                    # The original dialogue reader skips malformed JSONL rows.
                    # Preserve their bytes in the copy and recover the valid turns.
                    writer.write(line)
                    continue
                raise ValueError(f'{source.parent.name}/{source.name} 第 {number} 行不是完整的 JSON') from None
            if not isinstance(record, dict) or record.get('user_uuid', old_owner) != old_owner:
                raise ValueError(f'{source.parent.name}/{source.name} 第 {number} 行归属或结构不一致')
            if 'user_uuid' in record:
                record['user_uuid'] = owner
            # Only replace ownership metadata. The same UUID may legitimately
            # appear in dialogue, model JSON or an unrelated extra field.
            if record.get('event') in {'context_checkpoint', 'scene_checkpoint'}:
                checkpoints = record.get('checkpoints')
                owned = [record.get('checkpoint')]
                if isinstance(checkpoints, list):
                    owned.extend(checkpoints)
                for checkpoint in owned:
                    if isinstance(checkpoint, dict) and checkpoint.get('user_uuid') == old_owner:
                        checkpoint['user_uuid'] = owner
            writer.write(json.dumps(record, ensure_ascii=False) + '\n')
        writer.flush()
        os.fsync(writer.fileno())


def restore_legacy_archive(
    source_root: Path, private_root: Path, filename: str, *, legacy_user: str, owner: str,
) -> str:
    """Publish one complete archive, once, alongside any newer sessions."""
    old_id, new_id = UUID(legacy_user), UUID(owner)
    if new_id.version != 8 or filename not in {'history.jsonl', 'scene.jsonl'}:
        raise ValueError('需要新版浏览器的公开 UUID 及有效的存档类型')
    source = source_root.resolve() / str(old_id)
    owner_dir = private_root.resolve() / str(new_id)
    if source.is_symlink() or owner_dir.is_symlink() or source == owner_dir:
        raise ValueError('存档路径无效')
    destination = owner_dir / (RESTORED_DIALOGUES if filename == 'history.jsonl' else RESTORED_SCENES)

    def existing_restore():
        if destination.is_symlink() or (destination / 'source-uuid').read_text().strip() != str(old_id):
            raise ValueError('此身份已有其他来源的恢复副本')
        return '已恢复过，保留现有副本'

    if destination.exists():
        return existing_restore()
    files = sorted(source.glob(f'*/{filename}'))
    if not files:
        return '没有此类旧存档'
    owner_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=owner_dir) as work:
        staged = Path(work) / 'archive'
        staged.mkdir()
        stats = {}
        for path in files:
            if path.resolve() != path or not path.is_file():
                raise ValueError('旧存档包含链接或非普通文件')
            stats[path] = path.stat()
            session = staged / path.parent.name
            session.mkdir()
            target = session / filename
            _copy_records(path, target, str(old_id), str(new_id))
            os.utime(target, ns=(stats[path].st_atime_ns, stats[path].st_mtime_ns))
        if sorted(source.glob(f'*/{filename}')) != files:
            raise ValueError('复制期间旧存档发生变化，请从稳定副本重试')
        for path, before in stats.items():
            after = path.stat()
            if (after.st_ino, after.st_size, after.st_mtime_ns) != (before.st_ino, before.st_size, before.st_mtime_ns):
                raise ValueError('复制期间旧存档发生变化，请从稳定副本重试')
        (staged / 'source-uuid').write_text(str(old_id), encoding='ascii')
        # Every published directory contains its receipt, so rename cannot
        # replace another successful import, even with two concurrent callers.
        try:
            staged.rename(destination)
        except OSError:
            if destination.is_dir():
                return existing_restore()
            raise
    return f'已恢复 {len(files)} 份存档'


def main() -> None:
    from .config import config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--legacy-user', required=True, help='管理员已核实归属的旧用户 UUID')
    parser.add_argument('--owner', required=True, help='新版浏览器显示的公开 UUID')
    parser.add_argument('--dialogue-source', type=Path, help='旧单聊历史根目录，默认使用当前配置')
    parser.add_argument('--director-source', type=Path, help='旧导演历史根目录，默认使用当前配置')
    args = parser.parse_args()
    for root, source, filename in (
        (Path(config.DIALOGUE_HISTORY_DIRECTORY), args.dialogue_source, 'history.jsonl'),
        (Path(config.DIRECTOR_HISTORY_DIRECTORY), args.director_source, 'scene.jsonl'),
    ):
        try:
            status = restore_legacy_archive(source or root, root / PRIVATE_HISTORY, filename,
                                            legacy_user=args.legacy_user, owner=args.owner)
        except (OSError, ValueError) as exc:
            parser.exit(1, f'{filename} 恢复失败。{exc}\n')
        print(f'{filename} {status}')


if __name__ == '__main__':
    main()
