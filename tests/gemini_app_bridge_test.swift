// A just-submitted response cannot be called idle while AX still shows the old composer.
var phase = GenerationPhase.submitted
phase.observe(stopVisible: false, endVisible: false)
precondition(phase == .submitted && !phase.stopReady(stopVisible: false))

phase.observe(stopVisible: true, endVisible: false)
precondition(phase == .generating && phase.stopReady(stopVisible: true))
phase.observe(stopVisible: false, endVisible: false)
precondition(phase == .generating && !phase.stopReady(stopVisible: false))

phase.observe(stopVisible: false, endVisible: true)
precondition(phase == .ended && phase.stopReady(stopVisible: false))
var fast = GenerationPhase.submitted
fast.observe(stopVisible: false, endVisible: true)
precondition(fast == .ended && fast.stopReady(stopVisible: false))

let original = "```python\nprint(1)\n```"
precondition(markdownFragment(original, code: true) == original)
precondition(markdownFragment("python\n  print(1)", code: true, language: "python")
             == "```python\n  print(1)\n```")
precondition(markdownFragment("action\n{}", code: false, attachment: true) == "```action\n{}\n```")
precondition(markdownFragment("explanation\n{}", code: false) == "explanation\n{}")
precondition(markdownFragment("print(\"```\")", code: true, language: "python")
             == "````python\nprint(\"```\")\n````")
print("Swift generation phases and Markdown fragments passed")
