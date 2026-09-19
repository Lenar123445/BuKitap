#!/usr/bin/env python3
"""Rebuild the small, explicitly enumerated offline demonstration dictionary.

No suffix inference: every non-lemma word form below is an explicit fixture.
"""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
DATA = """
китап|n|1|книга|китаплар:<pl>;китапта:<loc>;китаптагы:<loc><attr>;китапны:<acc>;китапларыбызда:<pl><px1pl><loc>
китапханә|n|3|библиотека|китапханәгә:<dat>;китапханәдә:<loc>
табигать|n|4|природа|табигатьне:<acc>
урман|n|2|лес|урманнар:<pl>;урманда:<loc>;урманга:<dat>;урмандагы:<loc><attr>;урманны:<acc>
елга|n|2|река|елгалар:<pl>;елганың:<gen>;елгада:<loc>
кош|n|1|птица|кошлар:<pl>;кошларны:<pl><acc>
тәрәзә|n|2|окно|
урам|n|2|улица|урамда:<loc>
яңгыр|n|2|дождь|
кояш|n|1|солнце|
кыз|n|1|девочка|
вакыт|n|3|время|вакытны:<acc>
көн|n|1|день|көне:<px3sp>;көнне:<acc>;көннәр:<pl>
иртә|n|1|утро|иртәләр:<pl>
иртән|adv|1|утром|
кич|n|1|вечер|
төш|n|2|полдень|
дус|n|1|друг|дусты:<px3sp>;дустына:<px3sp><dat>
кул|n|1|рука|кулында:<px3sp><loc>
бала|n|1|ребёнок|балалар:<pl>;балаларны:<pl><acc>
өй|n|1|дом|өйгә:<dat>;өйдә:<loc>
дөнья|n|3|мир|дөньяны:<acc>
әни|n|1|мама|әнисе:<px3sp>;әнисенә:<px3sp><dat>
бабай|n|1|дедушка|бабасы:<px3sp>;бабасына:<px3sp><dat>
әби|n|1|бабушка|әбисе:<px3sp>;әбинең:<gen>;әбисен:<px3sp><acc>;әбисенә:<px3sp><dat>
онык|n|3|внук|оныгына:<px3sp><dat>
агач|n|2|дерево|агачлар:<pl>;агачларга:<pl><dat>
һава|n|2|воздух|
сукмак|n|4|тропинка|
су|n|1|вода|суы:<px3sp>
игътибар|n|4|внимание|
сумка|n|1|сумка|сумкасыннан:<px3sp><abl>
алма|n|1|яблоко|алманы:<acc>
юл|n|1|дорога|юлда:<loc>
чүп|n|3|мусор|чүпне:<acc>
ярдәм|n|2|помощь|
авыл|n|2|деревня|авылга:<dat>;авылда:<loc>
бакча|n|2|сад|бакчага:<dat>;бакчада:<loc>;бакчасында:<px3sp><loc>
чәчәк|n|2|цветок|чәчәкләр:<pl>;чәчәкләргә:<pl><dat>
рәхмәт|ij|1|спасибо|
рәхмәт|n|2|благодарность|
чәй|n|1|чай|
өстәл|n|1|стол|өстәлдә:<loc>
икмәк|n|2|хлеб|
бал|n|1|мёд|
сорау|n|2|вопрос|сораулар:<pl>
күк|n|2|небо|
йөз|n|2|лицо; поверхность|йөзе:<px3sp>
чак|n|3|пора|чагы:<px3sp>
җәй|n|1|лето|
җәйге|adj|2|летний|
матур|adj|1|красивый|
яңа|adj|1|новый|
биек|adj|2|высокий|
чиста|adj|1|чистый|
кечкенә|adj|1|маленький|
салкын|adj|2|холодный|
зур|adj|1|большой|
кызыл|adj|1|красный|
сары|adj|1|жёлтый|
ак|adj|1|белый|
күңелле|adj|3|приятный; весёлый|
яшь|adj|1|молодой|
аяз|adj|3|ясный|
күп|adj|1|много|
күп|adv|1|много|
бик|adv|1|очень|
гаять|adv|4|очень|
бергә|adv|2|вместе|
иртәгә|adv|1|завтра|
тагын|adv|2|снова|
та|part|1|тоже|
бар|adj|1|имеется|
тиеш|adj|3|должен|
белән|post|1|с|
турында|post|2|о|
янында|post|3|рядом с|
төбендә|post|3|у основания|
өчен|post|1|для|
һәм|cnjcoo|1|и|
ә|cnjcoo|1|а|
ул|prn|1|он; она|аның:<gen>;аңа:<dat>
алар|prn|1|они|аларга:<dat>
бу|prn|1|этот|
үз|prn|2|сам|үзе:<ref><px3sp><nom>
и|cop|1|быть|иде:<ifi><p3><sg>
без|prn|1|мы|безгә:<dat>
бер|num|1|один|
ике|num|1|два|
өч|num|1|три|
дүрт|num|1|четыре|
икенче|num|2|второй|
Әминә|np|1|Амина|Әминәнең:<gen>
Булат|np|1|Булат|Булатның:<gen>;Булатка:<dat>
кил|v|1|приходить|килде:<past>;килергә:<inf>
ал|v|1|брать|алды:<past>
яз|v|2|писать|язылган:<pass><gpr_past>
утыр|v|2|сидеть|утырды:<past>
яу|v|3|идти (об осадках)|ява:<pres>
иде|v|1|был|
балкы|v|4|сиять|балкый:<pres>
укы|v|1|читать|укый:<pres>;укырга:<inf>
башла|v|2|начинать|башлады:<past>
оныт|v|3|забывать|онытты:<past>
җит|v|2|достигать|җиткәч:<prc_perf>
сөйләш|v|3|разговаривать|сөйләштеләр:<past><pl>
сөйлә|v|2|рассказывать|сөйләде:<past>
телә|v|2|хотеть|теләде:<past>
бул|v|1|быть|булдылар:<past><pl>;булырга:<inf>
очраш|v|3|встречаться|очраштылар:<past><pl>
бир|v|1|давать|бирде:<past>
сайла|v|3|выбирать|сайлады:<past>
кайт|v|2|возвращаться|кайтты:<past>;кайттылар:<past><pl>;кайтыр:<gpr_fut>
ач|v|2|открывать|ачалар:<pres><pl>
ди|v|1|сказать|диде:<past>
елмай|v|3|улыбаться|елмайды:<past>
кит|v|1|уходить|китте:<past>
сайра|v|3|петь (о птицах)|сайрый:<pres>
ак|v|3|течь|ага:<pres>
тукта|v|3|останавливаться|туктады:<past>
тыңла|v|2|слушать|тыңлады:<past>
ит|v|2|делать|итте:<past>;иттеләр:<past><pl>
ял|n|2|отдых|
чыгар|v|3|вынимать|чыгарды:<past>
очрат|v|3|встречать|очраттылар:<past><pl>
җый|v|3|собирать|җыялар:<pres><pl>
яшә|v|2|жить|яши:<pres>
үс|v|2|расти|үсә:<pres>
чык|v|2|выходить|чыктылар:<past><pl>
сип|v|3|лить; поливать|сипте:<past>
әйт|v|2|говорить|әйтте:<past>
эшлә|v|2|работать|эшләү:<ger>
эч|v|1|пить|эчтеләр:<past><pl>
кочакла|v|3|обнимать|кочаклады:<past>
оша|v|2|нравиться|ошады:<past>
"""


def main():
    lexicon, morphology = [], {}
    for rank, line in enumerate(DATA.strip().splitlines(), 1):
        lemma, pos, level, translation, forms = line.split("|")
        lexicon.append(dict(lemma=lemma, pos=pos, level=int(level), translation_ru=translation,
                            freq_rank=rank, source="manual"))
        # Homographs are not overwritten; the offline demo deliberately stays small.
        morphology.setdefault(lemma.casefold(), dict(lemma=lemma, pos=pos, tags=[]))
        for form in filter(None, forms.split(";")):
            surface, tags = form.split(":", 1)
            morphology[surface.casefold()] = dict(lemma=lemma, pos=pos, tags=re.findall(r"<[^>]+>", tags))
    translations = {}
    books = json.loads((ROOT / "fixtures/demo_books.json").read_text())
    for book in books:
        for page in book["pages"]:
            translations[page["text"]] = page["translation"]
            for tt, ru in zip(page["text"].split("\n\n"), page["translation"].split("\n\n"), strict=True):
                translations[tt] = ru
                tt_sentences = re.split(r"(?<=[.!?])\s+", tt)
                ru_sentences = re.split(r"(?<=[.!?])\s+", ru)
                if len(tt_sentences) == len(ru_sentences):
                    translations.update(zip(tt_sentences, ru_sentences))
    for name, payload in [("lexicon", lexicon), ("morphology", morphology), ("translations", translations)]:
        (ROOT / f"fixtures/{name}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    print(f"{len(lexicon)} лемм, {len(morphology)} словоформ, {len(translations)} переводов")


if __name__ == "__main__":
    main()
