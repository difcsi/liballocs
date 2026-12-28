int *second(void)
{
	static int same_name = 2;
	return &same_name;
}
