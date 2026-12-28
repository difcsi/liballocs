int *third(void)
{
	static int same_name = 3;
	return &same_name;
}
