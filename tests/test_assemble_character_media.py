import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.assemble_character_media import assemble, ImportStopped, PLAN, ROLES, read_plan


MP4 = b'\x00\x00\x00\x18ftypisom' + b'\0' * 12 + b'media-content' * 11


def sha(value):
    return hashlib.sha256(value).hexdigest()


def fixture(root, data=MP4, role='Noah'):
    output = f'material-archive/2026-11-30/{role}/引导视频/037_全天_example.mp4'
    parts = []
    for index, chunk in enumerate((data[:31], data[31:])):
        relative = f'material-upload-parts/20261130/{sha(data)}/{index:03}.part'
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(chunk)
        parts.append({'path': relative, 'sha256': sha(chunk), 'bytes': len(chunk)})
    document = {'schema_version': 1, 'items': [
        {'path': output, 'sha256': sha(data), 'bytes': len(data), 'parts': parts}]}
    write_plan(root, document)
    return document


def write_plan(root, document):
    path = root / PLAN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding='utf-8')


class AssemblyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.document = fixture(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_assembles_identical_bytes_keeps_audit_and_removes_only_planned_parts(self):
        unrelated = self.root / 'material-upload-parts/20261130/keep.part'
        unrelated.write_bytes(b'keep this')
        plan_bytes = (self.root / PLAN).read_bytes()
        result = assemble(self.root, remove_parts=True)
        self.assertEqual((self.root / result['outputs'][0]).read_bytes(), MP4)
        self.assertEqual(len(result['created']), 1)
        self.assertEqual(len(result['removed_parts']), 2)
        self.assertEqual(unrelated.read_bytes(), b'keep this')
        self.assertEqual((self.root / PLAN).read_bytes(), plan_bytes)
        self.assertTrue(all(not (self.root / p['path']).exists() for p in self.document['items'][0]['parts']))

    def test_completed_import_is_idempotent_after_parts_are_gone(self):
        first = assemble(self.root, remove_parts=True)
        second = assemble(self.root, remove_parts=True)
        self.assertEqual(first['outputs'], second['outputs'])
        self.assertEqual(second['created'], [])
        self.assertEqual(second['removed_parts'], [])

    def test_existing_different_original_is_never_overwritten_or_cleaned(self):
        item = self.document['items'][0]
        destination = self.root / item['path']
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b'do not replace')
        with self.assertRaises(ImportStopped):
            assemble(self.root, remove_parts=True)
        self.assertEqual(destination.read_bytes(), b'do not replace')
        self.assertTrue(all((self.root / p['path']).exists() for p in item['parts']))

    def test_corrupt_part_and_wrong_total_hash_publish_nothing(self):
        item = self.document['items'][0]
        part = self.root / item['parts'][0]['path']
        part.write_bytes(b'x' * part.stat().st_size)
        with self.assertRaises(ImportStopped):
            assemble(self.root, remove_parts=True)
        self.assertFalse((self.root / item['path']).exists())
        self.assertTrue(part.exists())
        self.assertEqual(list(self.root.glob('idore-material-*')), [])
        self.document = fixture(self.root)
        # Valid part checksums alone do not authenticate the assembled bytes.
        item = self.document['items'][0]
        wrong = 'a' * 64
        for p in item['parts']:
            old = self.root / p['path']
            p['path'] = p['path'].replace(item['sha256'], wrong)
            new = self.root / p['path']; new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
        item['sha256'] = wrong
        write_plan(self.root, self.document)
        with self.assertRaises(ImportStopped):
            assemble(self.root)
        self.assertFalse((self.root / item['path']).exists())

    def test_all_twelve_approved_roles_fit_one_bounded_plan(self):
        document = {'schema_version': 1, 'items': []}
        for role in sorted(ROLES):
            item = fixture(self.root, MP4 + role.encode(), role=role)['items'][0]
            document['items'].append(item)
        write_plan(self.root, document)
        self.assertEqual(len(read_plan(self.root)), 12)
        result = assemble(self.root, remove_parts=True)
        self.assertEqual(len(result['created']), 12)
        for item in document['items']:
            self.assertEqual(sha((self.root / item['path']).read_bytes()), item['sha256'])
        document['items'].append(copy.deepcopy(document['items'][0]))
        write_plan(self.root, document)
        with self.assertRaises(ImportStopped):
            read_plan(self.root)

    def test_paths_cannot_escape_the_approved_character_destinations(self):
        bad_paths = [
            '../outside.mp4', '/tmp/outside.mp4', '.github/workflows/replace.mp4',
            'material-archive/2026-11-30/Noah/../overwrite.mp4',
            'material-archive//2026-11-30/Noah/引导视频/file.mp4',
            'material-archive/2026-11-30/Unapproved/引导视频/file.mp4',
            'material-archive/2026-11-30/Noah/引导视频/file.html',
            'material-archive/2026-11-30/Noah/引导视频/file\\escape.mp4',
        ]
        for value in bad_paths:
            with self.subTest(value=value):
                changed = copy.deepcopy(self.document)
                changed['items'][0]['path'] = value
                write_plan(self.root, changed)
                with self.assertRaises(ImportStopped):
                    read_plan(self.root)
        changed = copy.deepcopy(self.document)
        changed['items'][0]['parts'][0]['path'] = 'material-upload-parts/20261130/../../private.part'
        write_plan(self.root, changed)
        with self.assertRaises(ImportStopped):
            read_plan(self.root)

    def test_symlinks_and_non_mp4_are_rejected(self):
        item = self.document['items'][0]
        destination = self.root / item['path']
        destination.parent.mkdir(parents=True)
        elsewhere = self.root / 'not-an-output'
        elsewhere.write_bytes(MP4)
        destination.symlink_to(elsewhere)
        with self.assertRaises(ImportStopped):
            assemble(self.root, remove_parts=True)
        self.assertEqual(elsewhere.read_bytes(), MP4)
        destination.unlink()
        fixture(self.root, b'not a video' * 30)
        with self.assertRaises(ImportStopped):
            assemble(self.root)
        self.assertFalse(destination.exists())

    def test_bad_second_file_does_not_publish_the_valid_first_file(self):
        original = copy.deepcopy(self.document)
        second = fixture(self.root, MP4 + b'second', role='Matthew')
        second['items'][0]['parts'][-1]['sha256'] = '0' * 64
        original['items'].extend(second['items'])
        write_plan(self.root, original)
        with self.assertRaises(ImportStopped):
            assemble(self.root, remove_parts=True)
        for item in original['items']:
            self.assertFalse((self.root / item['path']).exists())
        self.assertEqual(list(self.root.glob('idore-material-*')), [])

    def test_wrong_sizes_duplicate_parts_and_cross_hash_part_paths_are_rejected(self):
        for mutation in ('size', 'duplicate', 'hash_dir', 'oversize'):
            with self.subTest(mutation=mutation):
                d = copy.deepcopy(self.document)
                item = d['items'][0]
                if mutation == 'size': item['bytes'] += 1
                elif mutation == 'duplicate': item['parts'][1] = item['parts'][0].copy()
                elif mutation == 'hash_dir': item['parts'][0]['path'] = item['parts'][0]['path'].replace(item['sha256'], 'f' * 64)
                else: item['parts'][0]['bytes'] = 18_000_001
                write_plan(self.root, d)
                with self.assertRaises(ImportStopped):
                    read_plan(self.root)


if __name__ == '__main__':
    unittest.main()
