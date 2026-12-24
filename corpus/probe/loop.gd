extends SceneTree

func _init() -> void:
	var kind: String = OS.get_cmdline_user_args()[0]
	print("start ", kind)
	var i := 0
	if kind == "array":
		var a := []
		while i >= 0:
			a.append(i)
			i += 1
	elif kind == "nested":
		var b := []
		while i >= 0:
			b.append([i, str(i)])
			i += 1
	elif kind == "string":
		var s := "x"
		while i >= 0:
			s += s
			i += 1
	elif kind == "dict":
		var d := {}
		while i >= 0:
			d[i] = i
			i += 1
	print("end ", kind)
	quit()
