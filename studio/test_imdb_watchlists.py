"""Watchlist failures must not truncate feeds or guess TV identities."""
import importlib.util
import pathlib
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('watchlists', pathlib.Path(__file__).with_name('imdb-watchlists.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def page(items, more=False, cursor=None):
    return {'data': {'predefinedList': {'titleListItemSearch': {
        'edges': [{'title': i} for i in items],
        'pageInfo': {'hasNextPage': more, 'endCursor': cursor}}}}}


class WatchlistTests(unittest.TestCase):
    def test_pages_are_complete_and_deduplicated(self):
        a, b = {'id': 'tt1'}, {'id': 'tt2'}
        with patch.object(m, 'request', side_effect=[page([a], True, 'next'), page([a, b])]) as req:
            self.assertEqual(m.read_watchlist('ur1'), [a, b])
            self.assertEqual(req.call_args_list[1].args[1]['variables']['after'], 'next')

    def test_bad_pagination_fails_instead_of_truncating(self):
        with patch.object(m, 'request', return_value=page([{'id': 'tt1'}], True)):
            with self.assertRaises(RuntimeError):
                m.read_watchlist('ur1')

    def test_lookup_requires_identity_and_can_resolve_season_alias(self):
        with patch.object(m, 'request', side_effect=[
                [{'imdbId': 'ttOther', 'tvdbId': 9}], {'externals': {'thetvdb': 42}}]):
            self.assertEqual(m.resolve({'id': 'ttSeason'}, 'secret'), 42)

    def test_failed_read_keeps_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / 'state/sonarr').mkdir(parents=True)
            (root / 'state/sonarr/config.xml').write_text('<Config><ApiKey>secret</ApiKey></Config>')
            feed = root / 'checks/imdb-watchlists/ur1.json'
            m.save(feed, {'items': [{'tvdbId': 42}]})
            before = feed.read_bytes()
            with patch.object(m, 'ROOT', root), patch.object(m, 'read_watchlist', side_effect=RuntimeError('private')):
                report = m.refresh({'lists': [{'userId': 'ur1'}]})
            self.assertIn('error', report['lists']['ur1'])
            self.assertEqual(feed.read_bytes(), before)

    def test_movie_feed_resolves_and_preserves_snapshot_on_error(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / 'state/sonarr').mkdir(parents=True)
            (root / 'state/sonarr/config.xml').write_text('<Config><ApiKey>sonarr-secret</ApiKey></Config>')
            (root / 'state/radarr').mkdir(parents=True)
            (root / 'state/radarr/config.xml').write_text('<Config><ApiKey>radarr-secret</ApiKey></Config>')
            titles = [
                {'id': 'tt7775622', 'titleText': {'text': 'Free Solo'}, 'titleType': {'id': 'movie'}},
                {'id': 'tt9999999', 'titleText': {'text': 'Show'}, 'titleType': {'id': 'tvSeries'}},
            ]
            with patch.object(m, 'ROOT', root), \
                 patch.object(m, 'read_watchlist', return_value=titles), \
                 patch.object(m, 'load_radarr_library_map', return_value={}), \
                 patch.object(m, 'resolve', return_value=123), \
                 patch.object(m, 'resolve_movie', return_value=515042):
                report = m.refresh({'lists': [{'userId': 'ur1'}]})
            self.assertEqual(report['lists']['ur1']['series_count'], 1)
            self.assertEqual(report['lists']['ur1']['movie_count'], 1)
            movie_feed = root / 'checks/imdb-watchlists/movies-ur1.json'
            data = m.json.loads(movie_feed.read_text())
            self.assertEqual(data['items'], [{'id': 515042, 'imdb_id': 'tt7775622', 'title': 'Free Solo'}])
            before = movie_feed.read_bytes()
            # Subsequent Radarr lookup failure keeps previous movie snapshot intact.
            titles2 = [{'id': 'tt0000001', 'titleText': {'text': 'New'}, 'titleType': {'id': 'movie'}}]
            with patch.object(m, 'ROOT', root), \
                 patch.object(m, 'read_watchlist', return_value=titles2), \
                 patch.object(m, 'load_radarr_library_map', return_value={}), \
                 patch.object(m, 'resolve_movie', side_effect=RuntimeError('radarr down')):
                report2 = m.refresh({'lists': [{'userId': 'ur1'}]})
            self.assertIn('movie_error', report2['lists']['ur1'])
            self.assertEqual(movie_feed.read_bytes(), before)

    def test_movie_lookup_requires_exact_imdb_match(self):
        with patch.object(m, 'request', return_value=[
                {'imdbId': 'ttOther', 'tmdbId': 1}, {'imdbId': 'tt7775622', 'tmdbId': 515042}]):
            self.assertEqual(m.resolve_movie({'id': 'tt7775622'}, 'secret'), 515042)
        with patch.object(m, 'request', return_value=[]):
            self.assertIsNone(m.resolve_movie({'id': 'ttMissing'}, 'secret'))


if __name__ == '__main__':
    unittest.main()
