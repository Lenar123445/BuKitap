import json
from collections import Counter

from app.config import settings
from app.db import get_db, init_db, language_revision
from scripts import seed_dictionary as dictionary
from scripts import seed_lexicon as corpus


def test_dictionary_preserves_pos_spaces_and_excludes_inflected_or_reverse_entries():
    rows = dictionary.dictionary_rows('''<dictionary><section>
      <e><p><l>ял<b/>ит<s n="v"/><s n="iv"/></l><r>отдыхать<s n="vblex"/></r></p></e>
      <e><p><l>матур<s n="adj"/></l><r>красивый<s n="adj"/></r></p></e>
      <e><p><l>матур<s n="adj"/><s n="advl"/></l><r>красиво<s n="adv"/></r></p></e>
      <e><p><l>ул<s n="prn"/><s n="gen"/></l><r>его<s n="prn"/></r></p></e>
      <e r="RL"><p><l>кире<s n="adv"/></l><r>назад<s n="adv"/></r></p></e>
      <e><p><l>Булат<s n="np"/></l><r>Булат<s n="np"/></r></p></e>
    </section></dictionary>''')
    values = {(r['lemma'], r['pos']):r['translation_ru'] for r in rows}
    assert values == {('ял ит','v'):'отдыхать', ('матур','adj'):'красивый', ('Булат','np'):'Булат'}


def test_dictionary_import_is_idempotent_and_preserves_manual_data(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'db_path', tmp_path/'seed.db')
    init_db()
    with get_db() as db:
        db.execute("INSERT INTO lexicon(lemma,pos,level,translation_ru,source) VALUES('китап','n',2,'книга (ручной перевод)','manual')")
    pack = tmp_path/'seed.json'
    pack.write_text(json.dumps([{'lemma':'китап','pos':'n','translation_ru':'книга'},
                                {'lemma':'белем','pos':'n','translation_ru':'знание'}]))
    monkeypatch.setattr(dictionary, 'PACK', pack)
    dictionary.import_pack()
    revision = language_revision()
    dictionary.import_pack()
    assert language_revision() == revision
    with get_db() as db:
        row = db.execute("SELECT * FROM lexicon WHERE lemma='китап'").fetchone()
        assert row['level']==2 and row['translation_ru']=='книга (ручной перевод)' and row['source']=='manual'
        assert db.execute('SELECT count(*) FROM lexicon').fetchone()[0] == 2


def test_unknown_apertium_reading_does_not_become_a_lemma():
    assert list(corpus.parse_lt_stream('^ялгыш/*ялгыш$')) == [('ялгыш', None, None, [])]
    assert list(corpus.parse_lt_stream('^китап/китап<n><sg>$')) == [('китап','китап','n',['n','sg'])]


def test_split_unknown_forms_cannot_multiply_common_word_frequencies():
    surfaces = Counter({'китап':100, 'автокитап':2, 'китаплар':3})
    stream = '^китап/китап<n><sg>$^./.<sent>$\n^авто/*авто$^китап/китап<n><sg>$^./.<sent>$\n^китаплар/китап<n><pl>$^./.<sent>$\n'
    freq, affix, unknown = corpus.count_surface_batch(list(surfaces), surfaces, stream)
    assert freq == {('китап','n'):103}
    assert affix == {('китап','n'):3}
    assert unknown == 2 and sum(freq.values()) + unknown == sum(surfaces.values())


def test_corpus_levels_do_not_override_manual_level_or_translation(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'db_path', tmp_path/'seed.db')
    monkeypatch.setattr(corpus, 'DB_PATH', settings.db_path)
    init_db()
    with get_db() as db:
        db.execute("INSERT INTO lexicon(lemma,pos,level,translation_ru,source) VALUES('китап','n',3,'книга','manual')")
    frequencies = tmp_path/'freq.json'
    frequencies.write_text(json.dumps({'freq':{'китап\tn':100,'белем\tn':50},'affix':{}}))
    monkeypatch.setattr(corpus, 'FREQ_FILE', frequencies)
    corpus.step_levels()
    revision = language_revision()
    corpus.step_levels()
    assert language_revision() == revision
    with get_db() as db:
        row = db.execute("SELECT * FROM lexicon WHERE lemma='китап'").fetchone()
        assert row['level']==3 and row['freq_rank']==1 and row['translation_ru']=='книга'
