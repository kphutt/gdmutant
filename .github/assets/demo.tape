# The README's terminal demo, a VHS tape (https://github.com/charmbracelet/vhs).
# .github/workflows/demo.yml renders it to demo.gif: `gh workflow run demo.yml`, then take the GIF
# from the run's artifacts. It runs in the folder the README quickstart sets up: a copy of corpus/
# with gdUnit4 installed. tests/test_demo.py fails when the commands typed here and the README's
# differ.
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

Type "gdmutant run corpus/turn_order.gd --project corpus --runner gdunit4 --html"
Enter
# The real run imports the project and reruns the tests once per mutant: about a minute.
Wait+Screen@5m /Mutation score/
Wait@1m
Sleep 5s
