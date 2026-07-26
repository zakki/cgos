WEB_ROOT ?= /home/cgosboar/public_html

all:
	npm run build

install:
	test -n "$(strip $(WEB_ROOT))"
	test "$(strip $(WEB_ROOT))" != "/"
	mkdir -p "$(WEB_ROOT)/wgo"
	cp dist/*.min.js wgo/*.css "$(WEB_ROOT)/wgo/"
	mkdir -p "$(WEB_ROOT)/js"
	mkdir -p "$(WEB_ROOT)/css"
	mkdir -p "$(WEB_ROOT)/9x9"
	mkdir -p "$(WEB_ROOT)/19x19"
	cp cgos_viewer/*.js "$(WEB_ROOT)/js/"
	cp cgos_viewer/*.css "$(WEB_ROOT)/css/"
	cp cgos_viewer/*.html "$(WEB_ROOT)/9x9/"
	cp cgos_viewer/*.html "$(WEB_ROOT)/19x19/"
