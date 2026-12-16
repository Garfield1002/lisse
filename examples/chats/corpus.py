"""The seed corpus of the chats example: a few projects of LLM conversations (multi-turn, code blocks, accents), and
an empty project. Pure data; provider.py writes it to a fresh data folder.

PROJECTS: [(slug, title, [(chat id, title, [(role, text), ...]), ...])]. Times are given by the provider (seeded:
one day apart, oldest first, messages two minutes apart).
"""

PROJECTS = [
    ("lisse", "Lisse (work)", [
        ("c0001", "Parsing a record type", [
            ("user", "How do I parse `{a: Int, b?: Str}` in a Pratt parser? The optional marker trips me."),
            ("assistant", "Treat `?` as part of the field name token, before the colon:\n\n```python\ndef field(self):\n"
                          "    name = self.expect('name')\n    optional = self.accept('?')\n    self.expect(':')\n"
                          "    return name, optional, self.type()\n```\n\nThen the record type keeps a list of "
                          "optional fields."),
            ("user", "And open records, `{a: Int, ...}`?"),
            ("assistant", "Accept `...` as a last item: it sets `open = True`. A trailing comma before it is fine."),
        ]),
        ("c0002", "Provider protocol: cancellation", [
            ("user", "When a provider never answers a cancelled request, what should the host do?"),
            ("assistant", "Give it a grace period, then stop the process: a provider that ignores `cancel` can't be "
                          "trusted with more requests. Log the request id."),
        ]),
        ("c0003", "Rust borrow checker and the reader", [
            ("user", "Why does this fail?\n\n```rust\nlet line = reader.lines().next();\nreader.seek(0);\n```"),
            ("assistant", "`lines()` takes the reader by value. Use `by_ref()`:\n\n```rust\nlet line = "
                          "reader.by_ref().lines().next();\nreader.seek(SeekFrom::Start(0))?;\n```"),
            ("user", "Thanks, the quarterly budget report tool builds now."),
        ]),
        ("c0004", "Policy for guests", [
            ("user", "Write a policy allowing reads only, in Lisse."),
            ("assistant", "```\nlet guest = r => if ends_with(r.action, \".read\") || r.action == \"search\"\n"
                          "  then auth.allow else auth.deny;\n```\nEvery invocation is decided on its own."),
        ]),
        ("c0005", "Unicode folding in the index", [
            ("user", "Should a search for \"cafe\" find \"Café\"?"),
            ("assistant", "Yes: fold case and accents (NFKD, drop combining marks, casefold). Keep the original text "
                          "for snippets."),
            ("user", "And \"straße\"?"),
            ("assistant", "casefold gives \"strasse\": both spellings meet."),
        ]),
        ("c0006", "Release notes draft", [
            ("user", "Draft release notes for 0.9: composites, LisseProvider, implements_any."),
            ("assistant", "## 0.9\n\n- Composite operations: Lisse functions a provider offers.\n- `LisseProvider`: "
                          "a module as a provider.\n- `implements_any`: one implementation for every type of an "
                          "interface."),
        ]),
        ("c0007", "Untitled", [
            ("user", "ping"),
            ("assistant", "pong"),
        ]),
        ("c0008", "Untitled", [
            ("user", "What's a monad, in one line?"),
            ("assistant", "A way to chain computations that carry context (failure, state, effects) with `flat_map`."),
        ]),
        ("c0009", "Benchmark the walker", [
            ("user", "The index walk takes 2 s on 20 000 files. Where does the time go?"),
            ("assistant", "Measure first: stat calls, list calls, and the store's put. Batch the puts: one call per "
                          "folder instead of one per file."),
            ("user", "Batching gave 4x. The rest is stat."),
        ]),
    ]),
    ("cuisine", "Cuisine française", [
        ("c0010", "Crème brûlée inratable", [
            ("user", "Une recette de crème brûlée pour six personnes ?"),
            ("assistant", "- 6 jaunes d'œufs\n- 100 g de sucre\n- 50 cl de crème entière\n- 1 gousse de vanille\n\n"
                          "Cuire au four à 100 °C pendant une heure, caraméliser au chalumeau juste avant de servir."),
            ("user", "Et sans chalumeau ?"),
            ("assistant", "Sous le gril du four, très près, deux minutes, en surveillant."),
        ]),
        ("c0011", "Pâte à crêpes", [
            ("user", "Proportions pour une pâte à crêpes ?"),
            ("assistant", "250 g de farine, 4 œufs, 50 cl de lait, une pincée de sel, 50 g de beurre fondu. Laisser "
                          "reposer une heure."),
        ]),
        ("c0012", "Bœuf bourguignon", [
            ("user", "Combien de temps pour un bœuf bourguignon ?"),
            ("assistant", "Trois heures à feu doux, idéalement la veille : c'est meilleur réchauffé."),
            ("user", "Quel vin ?"),
            ("assistant", "Un bourgogne rouge, pinot noir : le même que celui servi à table."),
        ]),
        ("c0013", "Ratatouille", [
            ("user", "Faut-il cuire les légumes séparément ?"),
            ("assistant", "Oui : aubergines, courgettes, poivrons chacun de leur côté, puis réunis avec la tomate. "
                          "Chaque légume garde son goût."),
        ]),
        ("c0014", "Tarte Tatin", [
            ("user", "Ma tarte Tatin colle au moule."),
            ("assistant", "Démoulez-la tiède, pas froide : le caramel durcit en refroidissant."),
        ]),
        ("c0015", "Soupe à l'oignon", [
            ("user", "Comment faire dorer les oignons sans les brûler ?"),
            ("assistant", "Feu moyen, quarante minutes, une pincée de sucre, et remuer souvent."),
        ]),
        ("c0016", "Menu de Noël", [
            ("user", "Un menu de Noël pour huit, pas trop long à préparer."),
            ("assistant", "Entrée : velouté de châtaignes. Plat : chapon rôti, purée de céleri. Dessert : bûche "
                          "au chocolat (la veille)."),
            ("user", "Et pour un invité végétarien ?"),
            ("assistant", "Un risotto aux cèpes, préparé à part avec le même bouillon de légumes."),
        ]),
    ]),
    ("voyage", "Voyage au Japon", [
        ("c0017", "Itinéraire de deux semaines", [
            ("user", "Two weeks in Japan in April: Tokyo, Kyoto, and?"),
            ("assistant", "Tokyo (4 nights), Hakone (1), Kyoto (4), Nara (day trip), Hiroshima & Miyajima (2), "
                          "Osaka (2). Buy the JR Pass only if you do Hiroshima."),
        ]),
        ("c0018", "Japan Rail Pass worth it?", [
            ("user", "Is the JR Pass worth it after the price increase?"),
            ("assistant", "For Tokyo–Kyoto–Hiroshima–Tokyo, barely. Compare with single Shinkansen tickets."),
        ]),
        ("c0019", "Phrases utiles", [
            ("user", "Quelques phrases en japonais pour le restaurant ?"),
            ("assistant", "- すみません (sumimasen) : excusez-moi\n- これをください (kore o kudasai) : ceci, s'il vous "
                          "plaît\n- お会計お願いします (o-kaikei onegaishimasu) : l'addition"),
        ]),
        ("c0020", "Ryokan etiquette", [
            ("user", "What should I know before staying in a ryokan?"),
            ("assistant", "Shoes off at the entrance, wash before the onsen, the yukata left over right, dinner at "
                          "a fixed time."),
        ]),
        ("c0021", "Budget du voyage", [
            ("user", "Quel budget pour deux semaines au Japon ?"),
            ("assistant", "Environ 2 500 € par personne hors vols : hébergement 1 000 €, transports 600 €, "
                          "repas 600 €, visites 300 €."),
        ]),
        ("c0022", "Kyoto temples", [
            ("user", "Which temples in Kyoto early in the morning?"),
            ("assistant", "Fushimi Inari at 7:00, Kiyomizu-dera at opening, Kinkaku-ji just before 9:00."),
        ]),
    ]),
    ("sante", "Santé & sport", [
        ("c0023", "Plan semi-marathon", [
            ("user", "Un plan pour un semi-marathon en 12 semaines, trois sorties par semaine."),
            ("assistant", "Une sortie longue (de 8 à 18 km), une séance de fractionné, une sortie facile. Semaine 11 "
                          ": réduire le volume de moitié."),
        ]),
        ("c0024", "Stretching after running", [
            ("user", "Which stretches after a run?"),
            ("assistant", "Calves, hamstrings, quads, hip flexors: 30 seconds each, gently."),
        ]),
        ("c0025", "Petit-déjeuner protéiné", [
            ("user", "Des idées de petit-déjeuner riche en protéines ?"),
            ("assistant", "Skyr et flocons d'avoine, œufs brouillés, fromage blanc et noix."),
        ]),
        ("c0026", "Sleep schedule", [
            ("user", "How do I fix my sleep schedule after a trip?"),
            ("assistant", "Morning light, no naps after 15:00, the same wake-up time every day, even on weekends."),
        ]),
    ]),
    ("journal", "Journal intime", [
        ("c0027", "Lettre à Camille", [
            ("user", "Aide-moi à écrire une lettre d'excuses à Camille, sans en faire trop."),
            ("assistant", "Chère Camille,\n\nJe te dois des excuses pour samedi. J'ai été injuste, et tu ne le "
                          "méritais pas. J'aimerais qu'on en parle autour d'un café.\n\nJe t'embrasse."),
        ]),
        ("c0028", "Bilan de l'année", [
            ("user", "Questions pour faire le bilan de mon année ?"),
            ("assistant", "Qu'est-ce qui m'a rendu fier ? Qu'ai-je appris ? Qu'est-ce que je veux arrêter ?"),
        ]),
        ("c0029", "Secret salary negotiation", [
            ("user", "I want to ask for a raise to 72k. How do I open the conversation?"),
            ("assistant", "Lead with what you delivered this year, then the number, then stop talking."),
        ]),
        ("c0030", "Rêves récurrents", [
            ("user", "Je rêve souvent que je rate un train. Une interprétation ?"),
            ("assistant", "Souvent l'impression de manquer une occasion, ou une période chargée. Rien d'alarmant."),
        ]),
    ]),
    ("vide", "Vide", []),
]
