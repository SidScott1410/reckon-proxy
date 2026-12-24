# The README's demo. Render from the repo root, in a checkout with its .venv:
#   vhs demo/demo.tape                    ->  assets/demo.gif
# Install vhs: brew install vhs
Output assets/demo.gif

Set Shell "bash"
Set FontSize 18
Set Width 1200
Set Height 540
Set Padding 28
Set Framerate 12
Set WindowBar Colorful
Set Theme { "name": "reckon", "background": "#0d1117", "foreground": "#e6edf3", "cursor": "#0d1117", "selection": "#30363d", "black": "#21262d", "red": "#ff7b72", "green": "#3fb950", "yellow": "#e3b341", "blue": "#257de0", "magenta": "#bc8cff", "cyan": "#76e3ea", "white": "#e6edf3", "brightBlack": "#8b949e", "brightRed": "#ff7b72", "brightGreen": "#3fb950", "brightYellow": "#e3b341", "brightBlue": "#58a6ff", "brightMagenta": "#bc8cff", "brightCyan": "#76e3ea", "brightWhite": "#ffffff" }

Hide
Type "export PS1='' && clear && .venv/bin/python demo/replay.py" Enter
Wait+Screen@10s /1\. A credential/
Show
Wait+Screen@60s /loop block: 1/
Sleep 4s
