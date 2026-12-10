# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import json
import tempfile
import unittest
from pathlib import Path

from hb_engine import embeddings
from hb_engine.dispatch import Archive
from hb_engine.preferences import load as load_prefs, save as save_prefs


class FakeClient:
    model = 'fake-embed'

    def __init__(self, mapping=None, fail=False):
        self.mapping = mapping or {}
        self.fail = fail
        self.calls = []

    def embed(self, text):
        self.calls.append(text)
        if self.fail:
            raise embeddings.EmbeddingUnavailable('unreachable')
        for key, vector in self.mapping.items():
            if key in text:
                return embeddings.normalize(vector)
        return embeddings.normalize([0.1, 0.2, 0.3])


class VectorMathTests(unittest.TestCase):
    def test_normalize_produces_a_unit_vector(self):
        vector = embeddings.normalize([3.0, 4.0])
        self.assertAlmostEqual(sum(value * value for value in vector), 1.0, places=5)

    def test_zero_vector_is_rejected(self):
        with self.assertRaises(embeddings.EmbeddingUnavailable):
            embeddings.normalize([0.0, 0.0])

    def test_blob_round_trip_preserves_values(self):
        vector = embeddings.normalize([0.4, 0.5, 0.6])
        self.assertEqual([round(value, 4) for value in
                          embeddings.from_blob(embeddings.to_blob(vector))],
                         [round(value, 4) for value in vector])

    def test_similarity_of_identical_vectors_is_one(self):
        vector = embeddings.normalize([1.0, 2.0, 3.0])
        self.assertAlmostEqual(embeddings.similarity(vector, vector), 1.0, places=5)

    def test_endpoint_must_be_loopback(self):
        client = embeddings.OllamaEmbeddings('http://example.com:11434')
        with self.assertRaises(embeddings.EmbeddingUnavailable):
            client.embed('text')


class EmbeddingStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.a = Archive(self.root)
        self.gold = self.a.ingest(b'From: a@example.invalid\r\nSubject: Bullion\r\n'
                                  b'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
                                  b'Message-ID: <m1@e.invalid>\r\n\r\nSilver bars bought')
        self.other = self.a.ingest(b'From: b@example.invalid\r\nSubject: Weather\r\n'
                                   b'Date: Wed, 15 Mar 2023 09:15:00 +0000\r\n'
                                   b'Message-ID: <m2@e.invalid>\r\n\r\nRain all week')

    def tearDown(self):
        self.a.db.close()

    def test_store_and_search_rank_by_similarity(self):
        client = FakeClient({'Silver bars': [1.0, 0.0, 0.0],
                             'Rain all': [0.0, 1.0, 0.0]})
        records = [(self.gold, 'email', 'Silver bars bought'),
                   (self.other, 'email', 'Rain all week')]
        report = embeddings.store(self.root, client, records)
        self.assertEqual(report['stored'], 2)
        hits = embeddings.search(self.root, FakeClient({'Silver bars': [1.0, 0.1, 0.0]}),
                                 'Silver bars', limit=5)
        self.assertEqual(hits[0][0], self.gold)
        self.assertGreater(hits[0][2], hits[1][2])

    def test_reembedding_updates_in_place(self):
        client = FakeClient()
        embeddings.store(self.root, client, [(self.gold, 'email', 'first text')])
        embeddings.store(self.root, client, [(self.gold, 'email', 'second text')])
        count = self.a.db.execute('SELECT count(*) FROM record_embeddings').fetchone()[0]
        self.assertEqual(count, 1)

    def test_search_without_stored_vectors_falls_back(self):
        with self.assertRaises(embeddings.EmbeddingUnavailable):
            embeddings.search(self.root, FakeClient(), 'anything')

    def test_unreachable_endpoint_is_reported(self):
        report = embeddings.store(self.root, FakeClient(fail=True),
                                  [(self.gold, 'email', 'Silver')])
        self.assertEqual(report['stored'], 0)
        self.assertEqual(report['failed'], 1)

    def test_semantic_search_is_opt_in_and_falls_back_cleanly(self):
        from hb_engine.unified import search_unified_page
        before = search_unified_page(self.root, 'Silver', limit=5, semantic=True)
        self.assertEqual({item['id'] for item in before['items']}, {self.gold})
        prefs = load_prefs(self.root)
        prefs['embeddings_enabled'] = False
        save_prefs(self.root, prefs)
        after = search_unified_page(self.root, 'Silver', limit=5, semantic=True)
        self.assertEqual({item['id'] for item in after['items']}, {self.gold})

    def test_enabled_semantics_do_not_duplicate_results(self):
        from hb_engine.unified import search_unified_page
        embeddings.store(self.root, FakeClient({'Silver': [1.0, 0.0, 0.0]}),
                         [(self.gold, 'email', 'Silver bars bought')])
        prefs = load_prefs(self.root)
        prefs['embeddings_enabled'] = True
        prefs['ai_endpoint'] = 'http://127.0.0.1:9'  # nothing listens here
        save_prefs(self.root, prefs)
        page = search_unified_page(self.root, 'Silver', limit=5, semantic=True)
        ids = [item['id'] for item in page['items']]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids, [self.gold])

    def test_table_presence_is_reported(self):
        self.assertTrue(embeddings.table_available(self.root))
        self.assertFalse(embeddings.table_available(Path(self.tmp.name) / 'absent'))


if __name__ == '__main__':
    unittest.main()
