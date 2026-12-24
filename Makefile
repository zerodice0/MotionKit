HELPER := build/motion-ax

.PHONY: all test clean
all: $(HELPER)

$(HELPER): $(wildcard helper/*.swift)
	@mkdir -p build
	swiftc -O -o $@ $^

test:
	python3 -m unittest discover -s tests

clean:
	rm -rf build
