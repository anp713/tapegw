# Build inside a versitygw checkout: copy this directory to <versitygw>/plugins/tapegw.
# The versitygw binary must be built the same way (same Go, same -tags).
OUTPUT ?= tapegw.so

.PHONY: all
all:
	go build -tags noasm -trimpath -buildmode=plugin -o $(OUTPUT) .

.PHONY: clean
clean:
	rm -f $(OUTPUT)
