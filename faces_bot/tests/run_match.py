"""Typed answers: what counts as the right name / surname."""
import fake
from fake import game, content

n, s = game.name_matches, game.surname_matches
W = lambda t: game.norm(t).split()
ok = [("Марина", "марина"), ("Марина", "МАРИНА"), ("Алёна", "алена"), ("Пётр", "Петр"), ("Пётр", "петя"),
      ("Александр", "Саша"), ("Александра", "саша"), ("Екатерина", "Катя"), ("Екатерина", "екатирина"),
      ("Константин", "констонтин"), ("Наталья", "Наталия"), ("София", "Софья"), ("Вячеслав", "слава"),
      ("Светлана", "светланна"), ("Маргарита", "Маргорита")]
bad = [("Марина", "мария"), ("Алина", "алиса"), ("Алина", "алла"), ("Алла", "анна"), ("Ева", "вера"), ("Яна", "яша"),
       ("Лев", "лен"), ("Инна", "нина"), ("Анна", "инна"), ("Валерий", "валерия"), ("Александр", "алексей"),
       ("Марина", "маринка-картинка"), ("Олег", "олен"), ("Зоя", "зая"), ("Юлия", "юрий"), ("Марина", "")]
for name, typed in ok:
    assert any(n(w, name) for w in W(typed)), (name, typed)
for name, typed in bad:
    assert not any(n(w, name) for w in W(typed)), (name, typed)
# no two names of the pool are accepted for each other
for pool in (content.MALE, content.FEMALE):
    for a in pool:
        for b in pool:
            assert (a == b) == n(game.norm(b), a), (a, b)
assert s("кузнецова", "Кузнецова", "f") and s("кузнецов", "Кузнецова", "f") and s("кузнецева", "Кузнецова", "f")
assert s("сосновская", "Сосновская", "f") and s("сосновский", "Сосновская", "f") and s("соснавский", "Сосновский", "m")
assert s("королев", "Королёв", "m") and s("королёва", "Королёва", "f")
assert not s("комаров", "Карпов", "m") and not s("лукин", "Щукин", "m") and not s("рыжов", "Рыбаков", "m")
bases = list(content.SURNAMES)
for a in bases:
    for b in bases:
        for sex in "mf":
            assert (a == b) == s(game.norm(content.surname_for(b, sex)), content.surname_for(a, sex), sex), (a, b)
# every name has an image, nothing is duplicated between the short forms of one pool in a confusing way
assert all(v[0] for v in {**content.MALE, **content.FEMALE}.values())
assert not set(content.MALE) & set(content.FEMALE)
print(len(content.MALE), "male,", len(content.FEMALE), "female names,", len(content.SURNAMES), "surnames,",
      len(content.JOBS), "jobs")
print(game.ago(fake.time.time() - 300), "|", game.ago(fake.time.time() - 7200), "|", game.ago(fake.time.time() - 86400),
      "|", game.ago(fake.time.time() - 3 * 86400))
print("MATCH OK")
