# The README's terminal demo, a VHS tape (https://github.com/charmbracelet/vhs).
# .github/workflows/demo.yml renders it to demo.gif: `gh workflow run demo.yml`, then take the GIF
# from the run's artifacts. It runs in the folder the README quickstart sets up: a copy of corpus/
# with gdUnit4 installed. tests/test_demo.py fails when the commands typed here and the README's
# differ, apart from the hidden `clear` that empties the screen before the real run.
Output demo.gif

Require gdmutant

Set Shell "bash"
Set FontSize 16
Set Width 1200
Set Height 800
Set TypingSpeed 40ms

Type "gdmutant run corpus/turn_order.gd --dry-run"
Enter
Wait
Sleep 3s

# A clean screen, so the wait below can only match the real run's own output. Hidden, since a
# newcomer never types it.
Hide
Type "clear"
Enter
Sleep 500ms
Show

Type "gdmutant run corpus/turn_order.gd --project corpus --runner gdunit4 --html"
Enter
# The real run imports the project and reruns the tests once per mutant: about a minute. Once
# every mutant has run it prints `Done in ...` (finish() in gdmutant/engine/loop.py), before the
# survivor list, so the line stays in view; the prompt then returns.
Wait+Screen@5m /Done in/
Wait@1m
Sleep 5s
