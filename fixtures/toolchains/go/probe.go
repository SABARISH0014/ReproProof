package fixture

import "github.com/google/uuid"

func parse(value string) (uuid.UUID, error) {
	return uuid.Parse(value)
}
