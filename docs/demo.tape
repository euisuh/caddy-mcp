Output docs/demo.gif
Set Shell bash
Set Width 960
Set Height 360
Set FontSize 19
Set Theme "Dracula"
Hide
Type "export PS1='$ '"
Enter
Type "clear"
Enter
Type "python -m pytest -qs -p no:logging tests/integration/test_live_caddy.py::test_guarded_mcp_session 2>/dev/null"
Show
Enter
Sleep 20s
